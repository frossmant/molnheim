<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';
$doc = REPOSITORY . '/blob/master/';
page_start('install.php', 'Install Molnheim', 'Install Molnheim with Docker Compose, connect your first KVM host and keep the panel up to date.');
?>
<article class="text">
  <h1>Install Molnheim</h1>
  <p class="lead">The panel runs in one container. Your KVM hosts can be other machines, and they need no agent from Molnheim.</p>

  <h2>What you need</h2>
  <ul>
    <li>A Linux machine with Docker Engine and Docker Compose 2.24 or newer. A Synology NAS with Container Manager works too.</li>
    <li>One or more KVM hosts with libvirt, reachable over SSH, TCP or TLS.</li>
    <li>For access from other machines, a reverse proxy with HTTPS in front of the panel.</li>
  </ul>

  <h2>Start the panel</h2>
  <p>The guided installer checks Docker, asks for a host name and a port, and waits until the panel answers.</p>
  <?= command("git clone " . REPOSITORY . ".git\ncd molnheim\n./install.sh") ?>
  <p>To do it by hand, copy the settings and start it with Compose:</p>
  <?= command("cp .env.example .env\nchmod 600 .env\ndocker compose up -d --wait") ?>

  <h2>Create the administrator</h2>
  <p>Read the one-time token, open <code>http://127.0.0.1:8080</code> and enter it.</p>
  <?= command("docker compose exec molnheim cat config/setup_token") ?>
  <p>If the panel runs on a server, open a tunnel from your computer first:</p>
  <?= command("ssh -L 8080:127.0.0.1:8080 user@server") ?>

  <h2>Add a KVM host</h2>
  <p>The first-run wizard can add one. To add more, open Infrastructure and press Add host. Choose SSH, TCP or TLS, then the organization, site and cluster the host belongs to. Over SSH, the panel signs in with its own key and checks the host's key before it connects, and you can test the connection before you save. The <a href="<?= e($doc) ?>doc/compute-nodes.md">guide to KVM hosts</a> covers SSH, TCP and TLS.</p>

  <h2>Choose who is told</h2>
  <p>Under Administration, Notifications you add the places that hear about crashes, full hosts and failed backups: Rocket.Chat, a webhook, e-mail, syslog or SNMP. The <a href="<?= e($doc) ?>doc/configuration.md#notifications">notification guide</a> has the details.</p>

  <h2>Without internet access</h2>
  <p>The <a href="<?= e($doc) ?>deploy/offline/README.md">air-gapped kit</a> packs the image and its files into one bundle. Build it on a connected machine, carry it over, and install it with Docker or Podman.</p>

  <h2>Update</h2>
  <p>Molnheim backs up its own database every night. An update keeps your data and migrates the database when the new container starts. The <a href="<?= e($doc) ?>doc/upgrading.md">upgrade guide</a> has the steps for each kind of installation.</p>
</article>
<?php page_end();
