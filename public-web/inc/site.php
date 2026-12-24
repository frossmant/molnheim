<?php
// What every page of the website shares: its settings, its headers and the frame around its content.
declare(strict_types=1);

const SITE_URL = 'https://molnheim.kladhest.se/';
const REPOSITORY = 'https://github.com/frossmant/molnheim';
const PAGES = ['index.php' => 'Overview', 'tour.php' => 'Tour', 'install.php' => 'Install', 'changelog.php' => 'Changelog'];

function e(string $text): string
{
    return htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

/** The version of the checkout the site is in, or of the file copied beside it. */
function version(): string
{
    foreach ([__DIR__ . '/../../VERSION', __DIR__ . '/../VERSION'] as $file) {
        if (is_readable($file)) {
            return trim((string) file_get_contents($file));
        }
    }
    return '';
}

/** What an address starts with: nothing, so the site also works in a folder, but the page for a missing one is shown anywhere. */
function root(): string
{
    return http_response_code() === 404 ? '/' : '';
}

/** An asset's address, a new one each time the file changes. */
function asset(string $path): string
{
    $file = __DIR__ . '/../assets/' . $path;
    return root() . 'assets/' . $path . (is_file($file) ? '?v=' . base_convert((string) filemtime($file), 10, 36) : '');
}

/** A picture of the panel, 1440 by 900, in the size the screen needs. */
function screenshot(string $name, string $alt, string $sizes, bool $first = false): string
{
    return sprintf(
        '<img src="%s" srcset="%s 1000w, %s 2000w" sizes="%s" width="1440" height="900" alt="%s"%s>',
        e(asset("img/$name-1000.webp")), e(asset("img/$name-1000.webp")), e(asset("img/$name-2000.webp")), e($sizes), e($alt),
        $first ? ' fetchpriority="high"' : ' loading="lazy" decoding="async"'
    );
}

function command(string $lines): string
{
    return '<div class="command"><pre><code>' . e(trim($lines)) . '</code></pre><button type="button" data-copy hidden>Copy</button></div>';
}

function page_start(string $page, string $title, string $description): void
{
    header('Content-Type: text/html; charset=utf-8');
    header("Content-Security-Policy: default-src 'none'; img-src 'self'; style-src 'self'; font-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
    header('X-Content-Type-Options: nosniff');
    header('Referrer-Policy: strict-origin-when-cross-origin');
    $address = SITE_URL . ($page === 'index.php' ? '' : $page);
    ?>
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title><?= e($title) ?></title>
<meta name="description" content="<?= e($description) ?>">
<meta name="color-scheme" content="light dark">
<link rel="canonical" href="<?= e($address) ?>">
<meta property="og:title" content="<?= e($title) ?>">
<meta property="og:description" content="<?= e($description) ?>">
<meta property="og:url" content="<?= e($address) ?>">
<meta property="og:image" content="<?= e(SITE_URL) ?>assets/img/share.png">
<link rel="icon" href="<?= e(asset('img/icon.svg')) ?>" type="image/svg+xml">
<link rel="preload" href="<?= root() ?>assets/fonts/familjen-grotesk-latin-wght-normal.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="<?= e(asset('site.css')) ?>">
<script src="<?= e(asset('site.js')) ?>" defer></script>
</head>
<body>
<a class="skip" href="#content">Skip to content</a>
<header class="top">
  <div class="wide">
    <a class="home" href="<?= root() ?: './' ?>"><picture><source srcset="<?= e(asset('img/logo-dark.svg')) ?>" media="(prefers-color-scheme: dark)"><img src="<?= e(asset('img/logo.svg')) ?>" width="190" height="44" alt="Molnheim"></picture></a>
    <nav aria-label="Site">
      <?php foreach (PAGES as $file => $name) { ?>
      <a href="<?= $file === 'index.php' ? (root() ?: './') : root() . e($file) ?>"<?= $file === $page ? ' aria-current="page"' : '' ?>><?= e($name) ?></a>
      <?php } ?>
      <a href="<?= e(REPOSITORY) ?>">Source</a>
    </nav>
  </div>
</header>
<main id="content">
<?php
}

function page_end(): void
{
    ?>
</main>
<footer class="bottom">
  <div class="wide">
    <p>Molnheim<?= version() !== '' ? ' ' . e(version()) : '' ?> is free software under the <a href="<?= e(REPOSITORY) ?>/blob/master/LICENSE">Apache License 2.0</a>. It is an independent fork of <a href="https://github.com/retspen/webvirtcloud">WebVirtCloud</a> by retspen and its contributors.</p>
    <p>This site sets no cookies and loads nothing from other sites.</p>
  </div>
</footer>
</body>
</html>
<?php
}
