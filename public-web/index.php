<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';

$levels = [
    'dashboard' => ['All organizations', 'What every customer or department uses, side by side.', 'The dashboard with three organizations and graphs of the CPU, memory and storage each uses'],
    'organization' => ['One organization', 'Its sites, and which of them is filling up.', 'An organization with its two sites'],
    'site' => ['One site', 'The clusters in that data center, each with its load over the last day.', 'A site with a production and a staging cluster'],
    'cluster' => ['One cluster', 'Its hosts, and which of their VMs are busy.', 'A cluster with graphs of its load and a heatmap of the virtual machines on its three hosts'],
    'vm' => ['One virtual machine', 'Its screen, its load and anything that needs a look.', 'A virtual machine with its screen, load and notifications'],
];
$work = [
    'Create' => 'Install from an ISO, clone a template, or start from a cloud image with a cloud-init template that installs packages and runs your commands at the first start. Bring a VM over from VMware as an OVA.',
    'Reach' => 'Open the VNC, SPICE or serial console in the browser. Mount an ISO from the same window.',
    'Move' => 'Migrate a running VM to another host while it keeps working, with its disks if the hosts share no storage. Empty a host for maintenance, or balance a cluster.',
    'Undo' => 'Take snapshots by hand or by schedule. Every saved setting of a VM is kept, so you can compare versions and roll one back.',
    'Change' => 'Add a disk, more memory or another network card while the VM runs, where the guest can take it. Molnheim says what waits for the next start.',
    'Survive' => 'Let a UPS tell when the power is gone, and Molnheim shuts the VMs down in order. When a host dies, start its VMs on the others. Molnheim tells you beforehand which ones would not fit, and prints the plan for the day the panel is down too.',
    'Plan' => 'See a year of load for each VM, which ones are larger than they need to be, and when each storage pool will be full. Report what each organization used in a month, with your own prices.',
];
page_start('index.php', 'Molnheim: a web panel for KVM hosts', 'Molnheim is a self-hosted web panel for KVM and libvirt. Create virtual machines, open their consoles, migrate them and back them up from your browser.');
?>
<section class="sky">
  <div class="wide">
    <h1>Run all your KVM hosts from one browser tab</h1>
    <p class="lead">Molnheim is a self-hosted panel for libvirt. Create virtual machines, open their consoles, move them between hosts and back them up. It runs in one container and connects to the hosts you already have.</p>
    <p class="actions"><a class="button" href="install.php">Install Molnheim</a> <a href="tour.php">Take the tour</a></p>
    <img class="ship" src="<?= e(asset('img/ship.svg')) ?>" width="400" height="264" alt="">
  </div>
</section>
<section class="sea">
  <div class="wide">
    <figure class="screen"><?= screenshot('dashboard', 'The Molnheim dashboard: totals for CPU, memory and storage, and a summary of each organization', '(min-width: 80rem) 76rem, 94vw', true) ?></figure>
  </div>
</section>

<section class="levels" id="levels">
  <div class="wide">
    <h2>From the whole fleet down to one machine</h2>
    <p class="lead">Start with the whole fleet and open one level at a time. The same numbers follow you down, so you can see where the load comes from.</p>
    <form class="drill">
      <fieldset>
        <legend class="hidden">Level to show</legend>
        <?php foreach ($levels as $key => [$name, $text]) { ?>
        <label class="depth-<?= array_search($key, array_keys($levels), true) ?>"><input type="radio" name="level" value="<?= e($key) ?>"<?= $key === 'organization' ? ' checked' : '' ?>><span><strong><?= e($name) ?></strong> <?= e($text) ?></span></label>
        <?php } ?>
      </fieldset>
      <div class="views">
        <?php foreach ($levels as $key => [, , $alt]) { ?>
        <figure class="screen" data-level="<?= e($key) ?>"><?= screenshot($key, $alt, '(min-width: 62rem) 50rem, 94vw') ?></figure>
        <?php } ?>
      </div>
    </form>
  </div>
</section>

<section class="feature">
  <div class="wide">
    <div>
      <h2>Find the busy machine at a glance</h2>
      <p>The heatmap has a tile for each VM, darker the busier it is. Color it by CPU, memory, disk traffic or how fast its storage answers. Amber and red mean it is close to its limit.</p>
      <p>At the top you get the busiest VMs of all. Open an organization, a site or a cluster, and you get that one's.</p>
    </div>
    <figure class="screen"><?= screenshot('heatmap', 'A heatmap of 66 virtual machines, a few of them red and amber', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="work">
  <div class="wide">
    <h2>What you do with it</h2>
    <dl>
      <?php foreach ($work as $verb => $text) { ?>
      <div><dt><?= e($verb) ?></dt><dd><?= e($text) ?></dd></div>
      <?php } ?>
    </dl>
  </div>
</section>

<section class="feature">
  <div class="wide">
    <div>
      <h2>It finds the problem and offers the fix</h2>
      <p>Molnheim reads the settings of every VM and looks for what slows it down or gets in the way later: an emulated network card, a disk that blocks snapshots, a missing guest agent.</p>
      <p>Most findings come with the change that solves them. You see the setting before and after, and what to check in the guest first. Then you apply it to one VM, or to all that have the same problem.</p>
      <p>It looks inside the guests too, and says when one of their disks is about to be full.</p>
      <p>The rules are yours to change. Turn one off, or write one for your own setup.</p>
    </div>
    <figure class="screen"><?= screenshot('health', 'The Health page listing findings for two virtual machines, each with a Remediate button', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature turned tinted">
  <div class="wide">
    <div>
      <h2>Backups you can trust</h2>
      <p>Press Back up beside a VM, choose several, or put them on a schedule. Backups are full or incremental, and a running VM keeps running, also one with a TPM such as Windows 11.</p>
      <p>Set how fast they may copy, so the storage has room for everything else. A scheduled backup that fails is tried again by itself.</p>
      <p>Molnheim can copy the newest one to a second place. It can also restore a few every week and start them, so you know that they work.</p>
      <p>Only one file lost? Open the backup in the browser and download it.</p>
    </div>
    <figure class="screen"><?= screenshot('backups', 'The virtual machines of a cluster with their restore points and a Back up button each', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature">
  <div class="wide">
    <div>
      <h2>Settings open beside your work</h2>
      <p>A VM's settings, a new host, a restore, a job or the panel's own administration: each opens at the side of the page you are on. Close it, and you are where you were.</p>
      <p>It asks before you lose something you typed. You can move around with the keyboard, and it fits a phone.</p>
    </div>
    <figure class="screen"><?= screenshot('administration', 'The settings of the panel, open at the side of the dashboard', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature turned tinted">
  <div class="wide">
    <div>
      <h2>Hear about it where you already look</h2>
      <p>Send events to your phone or browser, Rocket.Chat, a webhook, e-mail, syslog or as SNMP traps. The webhook has a ready format for Slack and Mattermost.</p>
      <p>Each target gets its own choice of events: a crashed VM, a full host, a failed backup, a migration, a sign-in. Limit it to some clusters or tags if you like.</p>
      <p>Set quiet hours, and only what is critical wakes you. The rest comes as one message in the morning.</p>
    </div>
    <figure class="screen"><?= screenshot('notifications', 'Four notification targets: e-mail, Rocket.Chat, syslog and SNMP', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature">
  <div class="wide">
    <div>
      <h2>See who misses which patch</h2>
      <p>Connect SUSE Multi-Linux Manager or Uyuni, and Molnheim shows which security patches your Linux VMs and hosts lack, with their CVEs.</p>
      <p>If you allow it, install them from the same list. Molnheim takes a snapshot of each VM first, works through them two at a time, and can restart the ones that need it.</p>
      <p>Plan it for the night, or let it patch a whole cluster: it empties one host at a time, patches and restarts it, and brings the VMs back.</p>
    </div>
    <figure class="screen"><?= screenshot('patches', 'The Patches page: virtual machines with the number of patches each misses, three of them chosen for installation', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature turned tinted">
  <div class="wide">
    <div>
      <h2>Know before the hardware gives up</h2>
      <p>Molnheim reads the sensors, disks, RAID arrays and network ports of your hosts. You hear of a worn SSD, a disk that dropped out of its array or a fan that slows down, while there is time to replace it.</p>
    </div>
    <figure class="screen"><?= screenshot('hardware', 'The Diagnostics page of a host with its sensors, disks and disk arrays', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature">
  <div class="wide">
    <div>
      <h2>A host fails, and its VMs start on another</h2>
      <p>Drag your hosts to A and B: B stands by for A, or both carry VMs. You see at once whether one side has room for all of the other. A DR site can wait behind them, and takes VMs only when neither can.</p>
      <p>Add the VMs that matter. When a host is lost, Molnheim makes sure through its BMC that it is off, and starts them on the others in the order you chose. The VMs do stop for that time: it is a restart, not a move without a gap.</p>
      <p>It takes shared storage and a BMC in each host. The readiness check asks all of it beforehand and lists what to fix first.</p>
    </div>
    <figure class="screen"><?= screenshot('availability', 'A redundancy group of a cluster: a host in A, one in B and two at the DR site, and whether each side has room for the other', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="feature turned tinted">
  <div class="wide">
    <div>
      <h2>Never give away more than you have</h2>
      <p>Each cluster has one account of its memory, processors and storage. VMs take from it, and so does the room that is kept for the day a host fails.</p>
      <p>Let Molnheim only tell you when it runs short, or refuse the VM that no longer fits. A department can have a share of its own, so that it cannot take the room of the others.</p>
      <p>Planning something bigger? Try twenty more VMs or one host less, and see what is left before you change anything.</p>
    </div>
    <figure class="screen"><?= screenshot('pool', 'The resource pool of a cluster: memory and processors that are free, and what each of its four hosts has left', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="access">
  <div class="wide">
    <h2>Give people their own machines, and nothing more</h2>
    <div class="columns">
      <p>Roles decide what someone may do with a VM: open its console, start it, take snapshots, back it up. Give a role to a person or a group, for one VM or a whole folder, and set a date when it ends.</p>
      <p>Sign in with a password and an authenticator app, a passkey, LDAP or your own OpenID Connect provider. Every change is written to a log with who made it, and from where.</p>
      <p>There is a REST API with personal tokens, and Prometheus can read hosts, VMs, storage and backups. The panel speaks English, Swedish, German, French, Turkish, Ukrainian and Chinese.</p>
    </div>
  </div>
</section>

<section class="start">
  <div class="wide">
    <h2>Try it on a host you have</h2>
    <p>You need Docker with Compose on Linux, and a KVM host the panel can reach over SSH.</p>
    <?= command("git clone " . REPOSITORY . ".git\ncd molnheim\n./install.sh") ?>
    <p><a class="button" href="install.php">Read the install steps</a></p>
  </div>
</section>
<?php page_end();
