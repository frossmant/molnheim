<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';
http_response_code(404);
page_start('404.php', 'Page not found: Molnheim', 'This page does not exist.');
?>
<article class="text">
  <h1>This page does not exist</h1>
  <p>The address may be old or mistyped. Go to the <a href="/">overview</a> or the <a href="/install.php">install steps</a>.</p>
</article>
<?php page_end();
