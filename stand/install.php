<?php
define('WP_INSTALLING', true);
require '/var/www/html/wp-load.php';
require_once ABSPATH . 'wp-admin/includes/upgrade.php';
if (!is_blog_installed()) {
    wp_install('PerfQA', 'benchadmin', 'operator@example.invalid', false, '', bin2hex(random_bytes(24)));
}
