"""Passwords and keys the panel must be able to read again, encrypted in the database. The key is made from MOLNHEIM_PASSWORD_KEY, or else from the
secret key, neither of which is in the database: a copy of the database alone gives none of them away. A panel backup has the secret key beside the
database, so only MOLNHEIM_PASSWORD_KEY, which it leaves out, protects them there."""
import base64
import json
import logging
import os
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import models, transaction

logger = logging.getLogger(__name__)
MARK = "sealed1:"
SHORT = "sealed2:"  # a key of a one-time code: django-otp's column has room for 80 characters, which Fernet's text does not fit


@lru_cache(maxsize=8)
def _cipher(secret):
    key = HKDF(hashes.SHA256(), 32, None, b"molnheim stored passwords").derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def _ciphers():
    """The one that encrypts first; what another of them encrypted is still read."""
    return [_cipher(secret) for secret in dict.fromkeys((settings.PASSWORD_KEY, settings.SECRET_KEY)) if secret]


class Unreadable(str):
    """What no key opens, as an empty text: saved again it stays as it is stored, so that the right key still opens it."""

    stored = ""


def seal(text):
    if isinstance(text, Unreadable):
        return text.stored
    return MARK + _ciphers()[0].encrypt(text.encode()).decode() if text else text


def unseal(stored):
    if not stored or not stored.startswith(MARK):
        return stored
    for cipher in _ciphers():
        try:
            return cipher.decrypt(stored.removeprefix(MARK).encode()).decode()
        except InvalidToken:
            continue
    logger.error("A stored password cannot be read: the secret key or MOLNHEIM_PASSWORD_KEY is another one than it was saved with")
    empty = Unreadable()
    empty.stored = stored
    return empty


@lru_cache(maxsize=8)
def _short_cipher(secret):
    return AESGCM(HKDF(hashes.SHA256(), 32, None, b"molnheim one-time codes").derive(secret.encode()))


def _open_short(stored, secret):
    data = base64.urlsafe_b64decode(stored.removeprefix(SHORT))
    return _short_cipher(secret).decrypt(data[:12], data[12:], None).hex()


def seal_key(key):
    """The key of a one-time code, hex, encrypted. One too long for the column, which the panel does not make, stays as it is."""
    if not key or key.startswith(SHORT):
        return key
    nonce = os.urandom(12)
    text = SHORT + base64.urlsafe_b64encode(nonce + _short_cipher(settings.PASSWORD_KEY or settings.SECRET_KEY).encrypt(nonce, bytes.fromhex(key), None)).decode()
    return text if len(text) <= 80 else key


def unseal_key(stored):
    """The key as hex; None when none of the panel's keys opens it."""
    if not stored.startswith(SHORT):
        return stored
    for secret in filter(None, (settings.PASSWORD_KEY, settings.SECRET_KEY)):
        try:
            return _open_short(stored, secret)
        except (InvalidTag, ValueError):
            continue
    logger.error("The key of a one-time code cannot be read: the secret key or MOLNHEIM_PASSWORD_KEY is another one than it was saved with")
    return None


def is_sealed(stored):
    return stored.startswith((MARK, SHORT))


def opens(stored, *secrets):
    """Whether one of these keys opens what is stored."""
    for secret in filter(None, secrets):
        if stored.startswith(SHORT):
            try:
                _open_short(stored, secret)
                return True
            except (InvalidTag, ValueError):
                continue
        try:
            _cipher(secret).decrypt(stored.removeprefix(MARK).encode())
            return True
        except InvalidToken:
            continue
    return False


class SealedField(models.CharField):
    """A CharField, whose max_length is the text's, kept encrypted. It cannot be searched for."""

    def get_internal_type(self):
        return "TextField"

    def from_db_value(self, value, expression, connection):
        return unseal(value)

    def get_prep_value(self, value):
        return seal(super().get_prep_value(value) if not isinstance(value, Unreadable) else value)


class SealedJSONField(models.TextField):
    """A dict kept encrypted, as JSON; {} when no key opens it."""

    def from_db_value(self, value, expression, connection):
        text = unseal(value)
        if isinstance(text, Unreadable):
            return UnreadableDict(text)
        return json.loads(text) if text else {}

    def to_python(self, value):
        return json.loads(value or "{}") if isinstance(value, str) else value

    def get_prep_value(self, value):
        return value.text.stored if isinstance(value, UnreadableDict) and not value else seal(json.dumps(value))


class UnreadableDict(dict):
    def __init__(self, text):
        super().__init__()
        self.text = text


def fields():
    from django.apps import apps

    return [(model, field) for model in apps.get_models() for field in model._meta.local_fields if isinstance(field, (SealedField, SealedJSONField))] + [code_keys()]


def code_keys():
    from django_otp.plugins.otp_totp.models import TOTPDevice

    return TOTPDevice, TOTPDevice._meta.get_field("key")


def seal_code_keys():
    """Has django-otp's devices keep their keys encrypted (accounts.apps)."""
    from django.db.models.signals import pre_save

    device, _field = code_keys()

    def bin_key(self):
        key = unseal_key(self.key)
        return bytes.fromhex(key) if key is not None else os.urandom(20)  # no code is right then, but a recovery code is

    def sealing(instance, raw=False, **_kwargs):
        instance.key = seal_key(instance.key)

    device.bin_key = property(bin_key)
    pre_save.connect(sealing, sender=device, weak=False, dispatch_uid="molnheim.sealed")


def _raw(model, field):
    """[(pk, what is stored)]"""
    from django.db import connection

    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {quote(model._meta.pk.column)}, {quote(field.column)} FROM {quote(model._meta.db_table)}")
        return cursor.fetchall()


def store(model, field, pk, value):
    from django.db import connection

    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {quote(model._meta.db_table)} SET {quote(field.column)} = %s WHERE {quote(model._meta.pk.column)} = %s", [value, pk])


def reseal():
    """Encrypts what is not, or with an earlier key; the worker's periodic task. It logs what no key opens."""
    first = _ciphers()[0]
    for model, field in fields():
        for pk, stored in _raw(model, field):
            if not stored:
                continue
            if (model, field) == code_keys():
                if not (is_sealed(stored) and opens(stored, settings.PASSWORD_KEY or settings.SECRET_KEY)):
                    key = unseal_key(stored)
                    if key is not None and (new := seal_key(key)) != stored:
                        model.objects.filter(pk=pk, key=stored).update(key=new)
                continue
            if stored.startswith(MARK):
                try:
                    first.decrypt(stored.removeprefix(MARK).encode())
                    continue
                except InvalidToken:
                    pass
            text = unseal(stored)
            if isinstance(text, Unreadable):
                continue
            with transaction.atomic():  # not over one changed meanwhile
                if dict(_raw(model, field)).get(pk) == stored:
                    store(model, field, pk, seal(text))


def unreadable():
    """How many stored passwords no key opens."""
    return sum(unseal_key(stored) is None if stored and stored.startswith(SHORT) else isinstance(unseal(stored), Unreadable)
               for model, field in fields() for _pk, stored in _raw(model, field))


def migrate(app, model, *names, back=False):
    """A migration's function that encrypts, or decrypts, the columns."""
    def change(apps, schema_editor):
        found = apps.get_model(app, model)
        for name in names:
            field = found._meta.get_field(name)
            for pk, stored in _raw(found, field):
                if stored:
                    store(found, field, pk, str(unseal(stored)) if back else stored if stored.startswith(MARK) else seal(stored))
    return change
