"""What the built-in rules find, for the tests: (key, value, tab, text) of each."""
from types import SimpleNamespace

from instances import rules


def _found(facts, chosen):
    return [(row.key, row.value, row.tab, row.text) for row in rules.check(facts, chosen)]


def findings(xml):
    """Of a definition alone, what the VM's own page tells."""
    return _found(rules.Facts(None, xml), [rule for rule in rules.BUILTIN.values() if rule.on_vm and rule.page == rules.CONFIGURATION])


def advised(vm):
    """What the Health page alone tells."""
    return _found(rules.Facts(vm), [rule for rule in rules.BUILTIN.values() if not rule.on_vm and rule.page == rules.CONFIGURATION])


def pressure(samples):
    return _found(rules.Facts(SimpleNamespace(tuning_samples=samples), "<domain/>"),
                  [rules.BUILTIN["cpu-pressure"], rules.BUILTIN["memory-pressure"]])
