<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';

$levels = [
    'dashboard' => ['All organizations', 'What every customer or department uses, side by side.', 'The dashboard with three organizations and the CPU, memory and storage each uses'],
    'organization' => ['One organization', 'Its sites, and which of them is filling up.', 'An organization with its two sites'],
    'site' => ['One site', 'The clusters in that data center.', 'A site with a production and a staging cluster'],
    'cluster' => ['One cluster', 'Each host and its last 24 hours.', 'A cluster with the load of its three hosts'],
    'vm' => ['One virtual machine', 'Its screen, load, disks and anything that needs a look.', 'A virtual machine with its screen, load and notifications'],
];
$work = [
    'Create' => 'Install from an ISO, clone a template, or start from a cloud image with a cloud-init template that installs packages and runs your commands at the first start.',
    'Reach' => 'Open the VNC, SPICE or serial console in the browser. Mount an ISO from the same window.',
    'Move' => 'Migrate a running VM to another host while it keeps working, with its disks if the hosts share no storage. Empty a host for maintenance, or balance a cluster.',
    'Protect' => 'Back up on a schedule, full or incremental, and copy the newest backup to a second place. Molnheim can restore one every week and start it, so you know it works.',
    'Undo' => 'Take snapshots by hand or by schedule. Every saved setting of a VM is kept, so you can compare versions and roll one back.',
    'Plan' => 'See a year of load for each VM, which ones are larger than they need to be, and when each storage pool will be full.',
];
page_start('index.php', 'Molnheim: a web panel for KVM hosts', 'Molnheim is a self-hosted web panel for KVM and libvirt. Create virtual machines, open their consoles, migrate them and back them up from your browser.');
?>
<section class="sky">
  <div class="wide">
    <h1>Run all your KVM hosts from one browser tab</h1>
    <p class="lead">Molnheim is a self-hosted panel for libvirt. Create virtual machines, open their consoles, move them between hosts and back them up. It runs in one container and connects to the hosts you already have.</p>
    <p class="actions"><a class="button" href="install.php">Install Molnheim</a> <a href="#levels">See how it works</a></p>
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

<section class="fixes">
  <div class="wide">
    <div>
      <h2>It finds the problem and offers the fix</h2>
      <p>Molnheim reads the settings of every VM and looks for what slows it down or gets in the way later: an emulated network card, a disk that blocks snapshots, a missing guest agent.</p>
      <p>Each finding comes with the change that solves it. You see the setting before and after, and what to check in the guest first. Then you apply it to one VM, or to all that have the same problem.</p>
    </div>
    <figure class="screen"><?= screenshot('health', 'The Health page listing findings for two virtual machines, each with a Remediate button', '(min-width: 62rem) 46rem, 94vw') ?></figure>
  </div>
</section>

<section class="access">
  <div class="wide">
    <h2>Give people their own machines, and nothing more</h2>
    <div class="columns">
      <p>Roles decide what someone may do with a VM: open its console, start it, take snapshots, back it up. Give a role to a person or a group, for one VM or a whole folder, and set a date when it ends.</p>
      <p>Sign in with a password and a second factor, a passkey, LDAP or your own OpenID Connect provider. Every change is written to a log with who made it, and from where.</p>
      <p>There is a REST API with personal tokens, and Prometheus can read hosts, VMs, storage and backups. The panel speaks English, Swedish, German, French, Turkish, Ukrainian and Chinese.</p>
    </div>
  </div>
</section>

<section class="start">
  <div class="wide">
    <h2>Try it on a host you have</h2>
    <p>You need Docker with Compose on Linux, and a KVM host the panel can reach over SSH, TCP or TLS.</p>
    <?= command("git clone " . REPOSITORY . ".git\ncd molnheim\n./install.sh") ?>
    <p><a class="button" href="install.php">Read the install steps</a></p>
  </div>
</section>
<?php page_end();
