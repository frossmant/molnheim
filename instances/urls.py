from django.urls import path

from computes import cover
from molnheim.middleware import panel_page

from . import chosen, export, mine, own_vm, setup, services, views, vmware
from .views.drift import keep_running
from .cloudinit import template as cloud_template
from .cloudinit import templates as cloud_templates
from .views.history import history, restore_settings
from .views.manage import manage, scheduled
from .views.quick import quick_action
from .views.restart import restart_vm
from .views.hardware import rename_vm
from .views.own_hardware import add_card, add_disk, remove_card, remove_disk
from .views.saved_views import saved_views
from .views.storage import grow_filesystem
from .views.usage import compare, usage
from .snapshot_schedule import schedule, schedules
from .expiry import set_expiry
from .wastebasket import change as change_binned, wastebasket
from .fixes import apply_fixes, suggested_fixes

app_name = "instances"

urlpatterns = [
    path("<int:pk>/quick/<str:action>/", quick_action, name="quick_action"),
    path("", views.index, name="index"),
    path("<int:pk>/rename/", rename_vm, name="rename_vm"),
    path("<int:pk>/manage/", manage, name="manage"),
    path("<int:pk>/schedule/", scheduled, name="scheduled"),
    path("<int:pk>/protection/", panel_page(cover.of_vm), name="protection"),
    path("cloud-init/", cloud_templates, name="cloud_templates"),
    path("cloud-init/new/", cloud_template, name="cloud_template_new"),
    path("cloud-init/<int:pk>/", cloud_template, name="cloud_template"),
    path("<int:pk>/hardware/disk/add/", add_disk, name="add_own_disk"),
    path("<int:pk>/hardware/disk/remove/", remove_disk, name="remove_own_disk"),
    path("<int:pk>/hardware/card/add/", add_card, name="add_own_card"),
    path("<int:pk>/hardware/card/remove/", remove_card, name="remove_own_card"),
    path("<int:pk>/fixes/", suggested_fixes, name="suggested_fixes"),
    path("<int:pk>/fixes/apply/", apply_fixes, name="apply_fixes"),
    path("<int:pk>/keep-running/", keep_running, name="keep_running"),
    path("<int:pk>/history/", history, name="history"),
    path("<int:pk>/history/<int:kept>/restore/", restore_settings, name="restore_settings"),
    path("<int:pk>/restart/", restart_vm, name="restart_vm"),
    path("chosen/", chosen.preview, name="chosen_vms"),
    path("backups-of/<int:pk>/", setup.backups_of, name="backups_of"),
    path("<int:pk>/defaults/", setup.set_defaults, name="set_defaults"),
    path("snapshots/schedules/", schedules, name="snapshot_schedules"),
    path("snapshots/schedules/new/", schedule, name="snapshot_schedule_new"),
    path("snapshots/schedules/<int:pk>/", schedule, name="snapshot_schedule"),
    path("saved-views/", saved_views, name="saved_views"),
    path("wastebasket/", wastebasket, name="wastebasket"),
    path("wastebasket/<int:pk>/", change_binned, name="wastebasket_change"),
    path("<int:pk>/grow/", grow_filesystem, name="grow_filesystem"),
    path("<int:pk>/expires/", set_expiry, name="set_expiry"),
    path("states/", views.states, name="states"),
    path("mine/<slug:part>/", mine.mine, name="mine"),
    path("find_address/", views.find_address, name="find_address"),
    path("export.csv", export.vms, name="export_vms"),
    path("report.xlsx", views.vm_report, name="vm_report"),
    path("flavors/", views.flavors, name="flavors"),
    path("flavor/create/", views.flavor_create, name="flavor_create"),
    path("flavor/<int:pk>/delete/", views.flavor_delete, name="flavor_delete"),
    path("<int:pk>/", views.instance, name="instance"),
    path("bulk_power/", views.bulk_power, name="bulk_power"),
    path("bulk_group/", views.bulk_group, name="bulk_group"),
    path("bulk_owner/", views.bulk_owner, name="bulk_owner"),
    path("bulk_tag/", views.bulk_tag, name="bulk_tag"),
    path("bulk_restart/", views.bulk_restart, name="bulk_restart"),
    path("bulk_snapshot/", views.bulk_snapshot, name="bulk_snapshot"),
    path("<int:pk>/poweron/", views.poweron, name="poweron"),
    path("<int:pk>/powercycle/", views.powercycle, name="powercycle"),
    path("<int:pk>/poweroff/", views.poweroff, name="poweroff"),
    path("<int:pk>/suspend/", views.suspend, name="suspend"),
    path("<int:pk>/resume/", views.resume, name="resume"),
    path("<int:pk>/force_off/", views.force_off, name="force_off"),
    path("<int:pk>/destroy/", views.destroy, name="destroy"),
    path("<int:pk>/migrate/", views.migrate, name="migrate"),
    path("<int:pk>/status/", views.status, name="status"),
    path("<int:pk>/screen/", views.screen, name="screen"),
    path("<int:pk>/addresses/", views.nic_addresses, name="nic_addresses"),
    path("<int:pk>/stats/", views.stats, name="stats"),
    path("<int:pk>/usage/", usage, name="usage"),
    path("compare/", compare, name="compare"),
    path("<int:pk>/osinfo/", views.osinfo, name="osinfo"),
    path("<int:pk>/rootpasswd/", views.set_root_pass, name="rootpasswd"),
    path("<int:pk>/add_public_key/", views.add_public_key, name="add_public_key"),
    path("<int:pk>/resizevm_cpu/", views.resizevm_cpu, name="resizevm_cpu"),
    path("<int:pk>/resize_memory/", views.resize_memory, name="resize_memory"),
    path("<int:pk>/resize_disk/", views.resize_disk, name="resize_disk"),
    path("<int:pk>/add_new_vol/", views.add_new_vol, name="add_new_vol"),
    path("<int:pk>/delete_vol/", views.delete_vol, name="delete_vol"),
    path("<int:pk>/add_owner/", views.add_owner, name="add_owner"),
    path("<int:pk>/add_existing_vol/", views.add_existing_vol, name="add_existing_vol"),
    path("<int:pk>/edit_volume/", views.edit_volume, name="edit_volume"),
    path("<int:pk>/detach_vol/", views.detach_vol, name="detach_vol"),
    path("<int:pk>/add_cdrom/", views.add_cdrom, name="add_cdrom"),
    path("<int:pk>/fstrim/", views.fstrim, name="fstrim"),
    path("<int:pk>/detach_cdrom/<str:dev>/", views.detach_cdrom, name="detach_cdrom"),
    path("<int:pk>/unmount_iso/", views.unmount_iso, name="unmount_iso"),
    path("<int:pk>/mount_iso/", views.mount_iso, name="mount_iso"),
    path("<int:pk>/media/", views.console_media, name="console_media"),
    path("<int:pk>/media/set/", views.set_console_media, name="set_console_media"),
    path("<int:pk>/refresh_iso/", views.refresh_iso, name="refresh_iso"),
    path("<int:pk>/snapshot/", views.snapshot, name="snapshot"),
    path("<int:pk>/delete_snapshot/", views.delete_snapshot, name="delete_snapshot"),
    path("<int:pk>/revert_snapshot/", views.revert_snapshot, name="revert_snapshot"),
    path("<int:pk>/create_external_snapshot/", views.create_external_snapshot, name="create_external_snapshot"),
    path("<int:pk>/revert_external_snapshot/", views.revert_external_snapshot, name="revert_external_snapshot"),
    path("<int:pk>/delete_external_snapshot/", views.delete_external_snapshot, name="delete_external_snapshot"),
    path("<int:pk>/set_vcpu/", views.set_vcpu, name="set_vcpu"),
    path("<int:pk>/processor_form/", views.processor_form, name="processor_form"),
    path("<int:pk>/set_cpu_type/", views.set_cpu_type, name="set_cpu_type"),
    path("<int:pk>/set_vcpu_hotplug/", views.set_vcpu_hotplug, name="set_vcpu_hotplug"),
    path("<int:pk>/set_autostart/", views.set_autostart, name="set_autostart"),
    path("<int:pk>/unset_autostart/", views.unset_autostart, name="unset_autostart"),
    path("<int:pk>/set_bootmenu/", views.set_bootmenu, name="set_bootmenu"),
    path("<int:pk>/unset_bootmenu/", views.unset_bootmenu, name="unset_bootmenu"),
    path("<int:pk>/set_bootorder/", views.set_bootorder, name="set_bootorder"),
    path("<int:pk>/change_xml/", views.change_xml, name="change_xml"),
    path("<int:pk>/set_guest_agent/", views.set_guest_agent, name="set_guest_agent"),
    path("<int:pk>/set_video_model/", views.set_video_model, name="set_video_model"),
    path("<int:pk>/set_rng/", views.set_rng, name="set_rng"),
    path("<int:pk>/set_tpm/", views.set_tpm, name="set_tpm"),
    path("<int:pk>/set_on_crash/", views.set_on_crash, name="set_on_crash"),
    path("<int:pk>/set_switches/", views.set_switches, name="set_switches"),
    path("<int:pk>/change_network/", views.change_network, name="change_network"),
    path("<int:pk>/add_network/", views.add_network, name="add_network"),
    path("<int:pk>/delete_network/", views.delete_network, name="delete_network"),
    path("<int:pk>/host_devices/", views.host_devices, name="host_devices"),
    path("<int:pk>/migrate_plan/", views.migrate_plan, name="migrate_plan"),
    path("<int:pk>/migrate_targets/", views.migrate_targets, name="migrate_targets"),
    path("<int:pk>/move_disk/", views.move_disk, name="move_disk"),
    path("<int:pk>/add_usb_hostdev/", views.add_usb_hostdev, name="add_usb_hostdev"),
    path("<int:pk>/delete_usb_hostdev/", views.delete_usb_hostdev, name="delete_usb_hostdev"),
    path("<int:pk>/add_pci_hostdev/", views.add_pci_hostdev, name="add_pci_hostdev"),
    path("<int:pk>/delete_pci_hostdev/", views.delete_pci_hostdev, name="delete_pci_hostdev"),
    path("<int:pk>/set_link_state/", views.set_link_state, name="set_link_state"),
    path("<int:pk>/set_qos/", views.set_qos, name="set_qos"),
    path("<int:pk>/unset_qos/", views.unset_qos, name="unset_qos"),  # no links to this one???
    path("<int:pk>/clone/", views.clone, name="clone"),
    path("<int:pk>/update_console/", views.update_console, name="update_console"),
    path("<int:pk>/change_options/", views.change_options, name="change_options"),
    path("<int:pk>/set_template/", views.set_template, name="set_template"),
    path("<int:pk>/set_remote_restart/", views.set_remote_restart, name="set_remote_restart"),
    path("<int:pk>/set_protected/", views.set_protected, name="set_protected"),
    path("<int:pk>/set_disk_limit/", views.set_disk_limit, name="set_disk_limit"),
    path("<int:pk>/set_tags/", views.set_tags, name="set_tags"),
    path(
        "<int:pk>/getvvfile/", views.getvvfile, name="getvvfile"
    ),  # no links to this one???
    path(
        "create/<int:compute_id>/",
        views.create_instance_select_type,
        name="create_instance_select_type",
    ),
    path(
        "create/<int:compute_id>/<str:arch>/<str:machine>/",
        views.create_instance,
        name="create_instance",
    ),
    path(
        "guess_mac_address/<vname>/", views.guess_mac_address, name="guess_mac_address"
    ),
    path("<int:pk>/services/", services.services, name="services"),
    path("<int:pk>/services/<int:check_id>/", services.change, name="service_change"),
    path("import/", vmware.import_vm, name="import_vm"),
    path("import/<int:compute_id>/", vmware.import_vm, name="import_vm"),
    path("new/", own_vm.new_vm, name="new_vm"),
    path("guess_clone_name/", views.guess_clone_name, name="guess_clone_name"),
    path("random_mac_address/", views.random_mac_address, name="random_mac_address"),
    path("<int:pk>/sshkeys/", views.sshkeys, name="sshkeys"),
]
