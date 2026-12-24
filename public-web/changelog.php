<?php
declare(strict_types=1);
require __DIR__ . '/inc/site.php';

/** The little Markdown the changelog uses: headings, lists, code and paragraphs. Everything else is shown as text. */
function render_changelog(string $markdown): string
{
    $html = '';
    $list = false;
    foreach (preg_split('/\R/', $markdown) ?: [] as $line) {
        $item = str_starts_with($line, '- ');
        if ($list && !$item && trim($line) !== '') {
            $html .= "</ul>\n";
            $list = false;
        }
        $text = preg_replace('/`([^`]+)`/', '<code>$1</code>', e(ltrim($line, '#- '))) ?? '';
        if (preg_match('/^(#{2,3}) /', $line, $mark)) {
            $tag = 'h' . strlen($mark[1]);
            $html .= "<$tag>$text</$tag>\n";
        } elseif ($item) {
            $html .= ($list ? '' : "<ul>\n") . "<li>$text</li>\n";
            $list = true;
        } elseif (trim($line) !== '' && !str_starts_with($line, '#') && !str_starts_with($line, '<!--')) {
            $html .= "<p>$text</p>\n";
        }
    }
    return $html . ($list ? "</ul>\n" : '');
}

$file = array_values(array_filter([__DIR__ . '/../changelog.md', __DIR__ . '/changelog.md'], 'is_readable'))[0] ?? null;
page_start('changelog.php', 'Molnheim changelog', 'What is new and what was fixed in each version of Molnheim.');
?>
<article class="text changes">
  <h1>Changelog</h1>
  <?php if ($file !== null) { ?>
  <?= render_changelog((string) file_get_contents($file)) ?>
  <?php } else { ?>
  <p>The list of changes is kept with the source. <a href="<?= e(REPOSITORY) ?>/blob/master/changelog.md">Read the changelog on GitHub</a>.</p>
  <?php } ?>
</article>
<?php page_end();
