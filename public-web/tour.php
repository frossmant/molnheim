<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';

// each picture of assets/img: what it shows, a few words about it, and the text for those who cannot see it
$parts = [
    'See the load' => [
        'cluster' => ['A cluster', 'The CPU, memory and disk I/O of its hosts over the last 24 hours, and the space used over the last 30 days.', 'A cluster with graphs of its CPU, memory, disk I/O and storage space, and a heatmap of its virtual machines by host'],
        'heatmap' => ['The busiest machines', 'Every VM as a tile, darker the busier it is. Switch between CPU, memory, disk I/O and disk response.', 'A heatmap of 56 virtual machines, a few of them red and amber'],
        'hardware' => ['The hardware', 'Temperatures, fans, disks, arrays and network ports of a host, with what warns first.', 'The Diagnostics page of a host with its sensors, disks and disk arrays'],
        'forecast' => ['Resource forecast', 'Where processors, memory, storage and network are heading, from the whole fleet down to one host or VM.', 'A graph of the storage used with a dashed line for the months to come'],
        'map' => ['The network map', 'Which ports carry which networks and VLANs, and which VMs are on them.', 'Lines from the ports of three hosts through a network to their virtual machines'],
        'usage' => ['Usage and cost', 'What the VMs of each organization had in a month, at your own prices. As a table, on paper, as CSV, by e-mail on the first of the month or through the API.', 'A table with the processors, memory, storage, backups and amount of three organizations'],
    ],
    'Look after the machines' => [
        'list' => ['All virtual machines', 'By host or in one list, with the CPU, memory and disk each uses now.', 'The list of virtual machines beside the inventory, with their CPU, memory and disk use'],
        'vm' => ['A virtual machine', 'Its screen, its load and what needs a look, on one page.', 'A virtual machine with its live screen, its load and its notifications'],
        'settings' => ['Its settings', 'They open beside the page you were on. Each says whether it applies now or at the next start.', 'The settings of a virtual machine open in a panel beside its page'],
        'remediate' => ['A fix before it is made', 'You see the old and the new value, and what to know about the guest first.', 'The change of a network card from e1000 to VirtIO, at the side of the Health page'],
        'patches' => ['Missing patches', 'What SUSE Multi-Linux Manager or Uyuni knows of your machines. Choose some and install, with a snapshot taken first.', 'The Patches page with three virtual machines chosen for installation'],
        'rules' => ['Rules of your own', 'Change what the Health page looks for, turn a rule off, or write one for your own setup.', 'The list of health rules, each with a switch, a severity and its fix'],
        'services' => ['Services that answer', 'The panel opens a web page, a port or a certificate in a VM itself, and tells you when it fails and when it is back.', 'A list of six service checks, one of which does not answer and one whose certificate ends soon'],
        'import' => ['From VMware', 'Choose an OVA, an OVF or a VMDK in a storage pool. You see what it holds and can change it before the VM is made.', 'The form to make a virtual machine of an OVA file'],
    ],
    'Keep them safe' => [
        'backups' => ['Backups of a cluster', 'Back up one VM or several from the list, or put them on a schedule.', 'The virtual machines of a cluster with their restore points and a Back up button each'],
        'vmbackups' => ['Backups of one machine', 'Its restore points and a button to make a new one, at the side of its page.', 'The backups of a virtual machine, each with a Restore button, beside its page'],
        'restore' => ['Restore', 'As a new VM, over the original, one disk, or single files.', 'The form to restore a backup as a new virtual machine, at the side of the list of backups'],
        'week' => ['The week ahead', 'Backups, snapshots, patches and the rest on one page, so that they do not get in each other\'s way.', 'Seven days side by side with the backups and snapshots planned on each'],
        'protection' => ['Protection', 'What each VM has, side by side: backups, snapshots, redundancy and its place in the start order.', 'A table of virtual machines with their last backup, snapshots, redundancy and start number'],
        'power' => ['Power cuts', 'What each UPS feeds, how long its battery lasts and when it shuts the VMs down. Practice it without cutting the power.', 'Two UPSes with their batteries, their hosts and when they shut down'],
        'availability' => ['Redundancy groups', 'Drag hosts to A and B, and to a DR site for the worst case. Each side says whether the others have room for its VMs. The same hosts can be in several groups, each with its own VMs and rules.', 'The sides A and B of a redundancy group with their hosts, and the DR site below them'],
        'order' => ['Start order', 'Drag the VMs into the order they start in after a power cut or on another host.', 'The start order of a cluster, a numbered list of its virtual machines'],
        'pool' => ['Resource pool', 'One account of what the hosts have, what VMs and redundancy take from it, and what is left.', 'The memory and processors of a cluster and of each of its hosts, used and free'],
        'readiness' => ['Ready for the worst?', 'One button asks the hosts, their BMCs, clocks, disks, UPSes and backups, and lists what to fix first.', 'A list of checks of a cluster, most of them fine, one host with a clock that is wrong'],
        'plan' => ['Recovery plan', 'What to do when everything was off, to print or to get by e-mail, as the panel may be down too.', 'A page with the hosts, their addresses and the steps to start everything again'],
        'failure' => ['A host that failed', 'Where each of its VMs can start instead, once its power is off.', 'The page of a failed host with another host chosen for each of its virtual machines'],
        'notifications' => ['Where events go', 'As many targets as you need, each with its own events.', 'Four notification targets: e-mail, Rocket.Chat, syslog and SNMP'],
        'rocketchat' => ['Which events go there', 'A name and a channel, then your choice of 45 events, for all hosts or only some clusters or tags.', 'The settings of a Rocket.Chat target'],
    ],
    'Run the panel' => [
        'administration' => ['Administration', 'All of it in one place, at the side of the page you are on.', 'The settings of the panel, open at the side of the dashboard'],
        'host' => ['Add a host', 'The panel needs an address and an SSH user. The form opens beside the list, and you can test the connection before you save.', 'The form for a new host beside the list of hosts'],
        'network' => ['A new network', 'Pick how the VMs reach the outside, and Molnheim fills in the rest it can. Storage pools and interfaces work the same way.', 'The form for a new NAT network at the side of the networks of a host'],
        'roles' => ['Roles', 'Use the ones that come with Molnheim, or make your own.', 'The list of roles and what each may do'],
    ],
];
page_start('tour.php', 'A tour of Molnheim', 'Pictures of Molnheim: the dashboard and its heatmap, a virtual machine, health rules, backups, notifications and roles.');
?>
<article class="tour">
  <div class="wide">
    <h1>A tour of the panel</h1>
    <p class="lead">Select a picture to see it in full size. The organizations and machines in them are invented.</p>
    <?php foreach ($parts as $part => $pictures) { ?>
    <section>
      <h2><?= e($part) ?></h2>
      <div class="gallery">
        <?php foreach ($pictures as $name => [$title, $text, $alt]) {
            $wide = count($pictures) % 2 === 1 && $name === array_key_first($pictures); ?>
        <figure>
          <a class="screen" href="<?= e(asset("img/$name-2000.webp")) ?>"><?= screenshot($name, $alt, $wide ? '(min-width: 80rem) 76rem, 94vw' : '(min-width: 62rem) 37rem, 94vw') ?></a>
          <figcaption><strong><?= e($title) ?></strong> <?= e($text) ?></figcaption>
        </figure>
        <?php } ?>
      </div>
    </section>
    <?php } ?>
  </div>
</article>
<?php page_end();
