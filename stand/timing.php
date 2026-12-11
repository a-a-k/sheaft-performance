<?php
// Worker service includes bootstrap. The low-load calibration captures query time separately.
if (PHP_SAPI === 'fpm-fcgi' && file_exists('/tmp/profile-on')) {
    $started = hrtime(true);
    register_shutdown_function(static function () use ($started) {
        global $wpdb;
        if (!isset($wpdb->queries) || !is_array($wpdb->queries)) {
            return;
        }
        $dbSeconds = array_sum(array_column($wpdb->queries, 1));
        $elapsedUs = (hrtime(true) - $started) / 1000;
        file_put_contents('/tmp/service.tsv', sprintf("%.3f\t%.3f\t%d\n",
            $elapsedUs, $dbSeconds * 1e6, count($wpdb->queries)), FILE_APPEND | LOCK_EX);
    });
}
