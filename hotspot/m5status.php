<?php
/*
 * m5status.php v1.12 — JSON status endpoint for M5Stack CoreS3 D-STAR/YSF/DMR monitor
 *
 * v1.12: "label" (free text stored in /etc/hotspot_label, else the linked
 *        reflector) and "label_set"; POST label=... with the header
 *        X-Hotspot-Label: 1 changes it.
 * v1.11: added rx_freq / tx_freq (MHz, from /etc/mmdvmhost [Info]) for the hotspot displays.
 * v1.10: a corrupt network packet put non-UTF-8 bytes in the MMDVM log, so
 *        json_encode() failed and the page returned an empty body (hotspot read
 *        offline). Invalid bytes are now substituted instead of failing.
 * v1.9: YSF link state now read from YSFGateway-*.log (14 days), so a quiet
 *       reflector with no recent traffic no longer reads 'unknown'.
 * v1.8: DMR via DMRGateway (MMDVMHost -> 127.0.0.1) with no gateway log showed
 *       'unknown' while passing traffic; the network is now named from the
 *       enabled [DMR Network n] block of /etc/dmrgateway. Gateway logs 14 days.
 * v1.7: DMR hotspots running plain MMDVMHost (a direct master, no DMRGateway
 *       and so no DMRGateway-*.log) showed 'unknown'. Link state now comes from
 *       the MMDVM log's own login/timeout lines, or recent network traffic, and
 *       the master is named from /etc/mmdvmhost + DMR_Hosts.txt.
 *
 * v1.6: an ircDDBGateway restart/reboot now resets the D-STAR link state to
 *       'unlinked'. Before, the last "link to X established" line from before
 *       the restart kept showing "linked" even when the startup link failed
 *       ("REF001 C NOT FOUND" -- it fires before the D-Plus host list loads).
 *       A successful startup link still sets 'linked' via its own line.
 *
 * v1.5: DMR lastheard entries were showing the numeric radio ID
 *       (e.g. "5053139") instead of a callsign -- that's genuinely
 *       what MMDVMHost logs for DMR (unlike D-STAR/YSF, which log
 *       callsigns directly), so this resolves it against WPSD's own
 *       /usr/local/etc/DMRIds.dat radioid.net snapshot, the same
 *       database the web dashboard already uses. IDs not (yet) in
 *       that database -- unregistered, or a talkgroup/system ID --
 *       still show as the raw number, same as before.
 *
 * v1.4: confirmed DMR lastheard parsing against real live traffic
 *       (192.168.4.56's DMR master got reconfigured and connected) --
 *       the v1.3 format guess was correct, no changes needed there.
 *       Added positive DMR link detection now that a real "connection
 *       succeeded" message exists to key off: "DMR+_NETWORK, Logged
 *       into the master successfully". Whichever of the last login or
 *       last timeout is more recent wins. This also fixed a real v1.3
 *       bug: a box that failed, then got reconfigured and reconnected
 *       to a *different* network kept showing 'unlinked', because the
 *       old timeout was still within the 10-minute recency window and
 *       nothing accounted for a later success overriding it.
 *
 * v1.3: added DMR lastheard + connection-failure detection, for
 *       hotspots running DMRGateway. Written without a live confirmed
 *       sample (see v1.4 above for how that was resolved) -- DMR Slot
 *       header/end-of-voice-transmission parsing is based on
 *       MMDVMHost's standard documented log format (mirrors D-STAR's
 *       header/end pattern: "DMR Slot N, received RF|network voice
 *       header from CALL to TG N" / "... end of voice transmission
 *       from CALL, N seconds, ...").
 *
 * v1.2: added YSF (System Fusion) support, for hotspots running
 *       YSFGateway instead of ircDDBGateway (confirmed on Americalink,
 *       which turned out to be YSF, not D-STAR as its name suggested).
 *       YSFGateway's own log doesn't record explicit link/unlink events
 *       the way ircDDBGateway does, so YSF link state + lastheard are
 *       both derived from the MMDVM log's "YSF, received network data
 *       from CALL to DG-ID N at REFLECTOR" / "YSF, network watchdog has
 *       expired, N seconds" line pairs -- same style as D-STAR's
 *       existing MMDVM-header fallback, just used as the primary source
 *       since there's no gateway-log equivalent to prefer over it.
 *
 * v1.1: link-state parsing matched to actual WPSD ircDDBGateway log lines
 *       ("D-Plus link to REF023 C established", "... has failed",
 *        "Removing outgoing ... link", "has unlinked"), greps the whole
 *       gateway log (today + yesterday) instead of a tail window, and
 *       falls back to the most recent "via REFxxx X" in the MMDVM log.
 *
 * Install:
 *   scp to /home/pi-star/dstar-web/m5status.php
 *   sudo cp /home/pi-star/dstar-web/m5status.php /var/www/dashboard/
 *   sudo chown www-data:www-data /var/www/dashboard/m5status.php
 *
 * Debug: http://192.168.4.23/m5status.php?debug=1
 */

header('Content-Type: application/json');
header('Cache-Control: no-cache');

$LOGDIR     = '/var/log/pi-star';
$TAIL_LINES = 600;   // how far back to look in today's MMDVM log
$MAX_HEARD  = 6;     // max last-heard entries to return

$debug = isset($_GET['debug']);
$dbg   = array();

/* ---------- label: free text shown next to the hotspot name ---------- */

$LABEL_FILE = '/etc/hotspot_label';   // created by install_m5status.sh, owned by www-data

if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    // the custom header stops another web site's page from posting here through your browser
    if (!isset($_SERVER['HTTP_X_HOTSPOT_LABEL']) || !isset($_POST['label'])) {
        http_response_code(400);
        exit(json_encode(array('ok' => false, 'msg' => 'bad request')));
    }
    $t = trim((string)$_POST['label']);
    if (strlen($t) > 24 || preg_match('/[^\x20-\x7E]|[<>"\\\\]/', $t)) {
        exit(json_encode(array('ok' => false, 'msg' => 'label: up to 24 plain characters, no < > quotes or backslash')));
    }
    // Pi-Star keeps its SD card read-only: open it just long enough to write
    $ro = file_exists($LABEL_FILE) && !is_writable($LABEL_FILE)
        && preg_match('/^\S+ \/ \S+ ro[, ]/m', (string)@file_get_contents('/proc/mounts'));
    if ($ro) shell_exec('sudo mount -o remount,rw /');
    $done = @file_put_contents($LABEL_FILE, $t . "\n") !== false;
    if ($ro) shell_exec('sync; sudo mount -o remount,ro /');
    exit(json_encode(array('ok' => $done, 'msg' => $done ? 'label saved' : 'could not save: run the m5status installer again')));
}

/* ---------- helpers ---------- */

function tail_file($path, $lines) {
    if (!is_readable($path)) return array();
    $out = shell_exec('tail -n ' . intval($lines) . ' ' . escapeshellarg($path));
    if ($out === null) return array();
    return explode("\n", $out);
}

function newest_log($dir, $prefix) {
    $files = glob($dir . '/' . $prefix . '-*.log');
    if (!$files) return null;
    usort($files, function ($a, $b) { return strcmp($b, $a); }); // name sort = date sort
    return $files[0];
}

/* MMDVMHost + ircDDBGateway log timestamps are UTC */
function log_ts_to_epoch($ts) {
    return strtotime($ts . ' UTC');
}

function norm_target($t) {
    return preg_replace('/\s+/', ' ', trim($t));
}

/* ---------- system info ---------- */

$resp = array();
$resp['time']     = time();
$resp['hostname'] = trim(@file_get_contents('/etc/hostname'));

$t = @file_get_contents('/sys/class/thermal/thermal_zone0/temp');
$resp['cpu_temp'] = ($t !== false) ? round(intval($t) / 1000.0, 1) : null;

$u = @file_get_contents('/proc/uptime');
$resp['uptime'] = ($u !== false) ? intval(floatval(explode(' ', $u)[0])) : null;

$load = sys_getloadavg();
$resp['load'] = round($load[0], 2);

$resp['mmdvm_running'] = (trim(shell_exec('pgrep -x MMDVMHost')) !== '');
$resp['rx_freq'] = null;
$resp['tx_freq'] = null;
if (is_readable('/etc/mmdvmhost')) {
    $ini = (string)@file_get_contents('/etc/mmdvmhost');
    if (preg_match('/^RXFrequency=(\d+)/m', $ini, $m)) $resp['rx_freq'] = round(intval($m[1]) / 1000000, 4);
    if (preg_match('/^TXFrequency=(\d+)/m', $ini, $m)) $resp['tx_freq'] = round(intval($m[1]) / 1000000, 4);
}

/* ---------- D-STAR link state (ircDDBGateway log, full-file grep) ---------- */

$link = array('state' => 'unknown', 'target' => '', 'since' => null);

$gwfiles = glob($LOGDIR . '/ircDDBGateway-*.log');
if (!$gwfiles) $gwfiles = glob($LOGDIR . '/ircddbgateway-*.log');

if ($gwfiles) {
    sort($gwfiles);                          // oldest -> newest (date in name)
    $gwfiles = array_slice($gwfiles, -14);   // link line can be many days old (no restart since)

    $cmd = 'grep -hE '
         . escapeshellarg('link to .* established|link to .* has failed|Removing outgoing|has unlinked|Starting ircDDB Gateway daemon')
         . ' ' . implode(' ', array_map('escapeshellarg', $gwfiles)) . ' 2>/dev/null';
    $glines = explode("\n", (string)shell_exec($cmd));

    foreach ($glines as $line) {
        $when = null;
        if (preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/', $line, $tm)) {
            $when = log_ts_to_epoch($tm[1]);
        }

        // Gateway (re)started: every link from before it is gone
        if (preg_match('/Starting ircDDB Gateway daemon/i', $line)) {
            $link = array('state' => 'unlinked', 'target' => '', 'since' => $when);
            if ($debug) $dbg['link_line'] = trim($line);
        }
        // "D-Plus link to REF023 C established" / "DCS link to DCS006 C established"
        // / "DExtra link to XRF999 A established"
        elseif (preg_match('/link to ((?:REF|XRF|DCS|XLX)\d+\s+[A-Z]) established/i', $line, $m)) {
            $link = array('state' => 'linked', 'target' => norm_target($m[1]), 'since' => $when);
            if ($debug) $dbg['link_line'] = trim($line);
        }
        // "link to REF023 C has failed" — but NOT "has failed to connect",
        // which refers to a pending link that never came up
        elseif (preg_match('/link to ((?:REF|XRF|DCS|XLX)\d+\s+[A-Z]) has failed(?! to connect)/i', $line, $m)) {
            if ($link['state'] === 'linked' && norm_target($m[1]) === $link['target']) {
                $link = array('state' => 'unlinked', 'target' => '', 'since' => $when);
                if ($debug) $dbg['link_line'] = trim($line);
            }
        }
        // "Removing outgoing D-Plus link VK3EI  B, REF023 C"
        elseif (preg_match('/Removing outgoing .*link .*?,\s*((?:REF|XRF|DCS|XLX)\d+\s+[A-Z])/i', $line, $m)) {
            if ($link['state'] === 'linked' && norm_target($m[1]) === $link['target']) {
                $link = array('state' => 'unlinked', 'target' => '', 'since' => $when);
                if ($debug) $dbg['link_line'] = trim($line);
            }
        }
        // "Remote control user has unlinked ..."
        elseif (preg_match('/has unlinked/i', $line)) {
            $link = array('state' => 'unlinked', 'target' => '', 'since' => $when);
            if ($debug) $dbg['link_line'] = trim($line);
        }
    }
    if ($debug) $dbg['gw_files'] = $gwfiles;
} else {
    if ($debug) $dbg['gw_files'] = 'NOT FOUND';
}

/* ---------- last heard (MMDVM log) ---------- */

$heard = array();   // list, newest last
$open  = array();   // call (or '__ysf__' sentinel) => index into $heard, awaiting end-of-tx
$lastVia = '';      // most recent D-STAR "via REFxxx X" seen (fallback link source)
$lastViaTime = null;
$ysfVia = '';       // most recent YSF "at REFLECTOR" seen (link source -- there's no
$ysfViaTime = null; // gateway-log equivalent to prefer over this, so it's not just a fallback)

$mmlog = newest_log($LOGDIR, 'MMDVM');
if ($mmlog !== null) {
    $lines = tail_file($mmlog, $TAIL_LINES);
    foreach ($lines as $line) {
        $isDstar = strpos($line, 'D-Star') !== false;
        $isYsf   = strpos($line, 'YSF') !== false;
        $isDmr   = strpos($line, 'DMR Slot') !== false;
        if (!$isDstar && !$isYsf && !$isDmr) continue;

        if (!preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/', $line, $tm)) continue;
        $when = log_ts_to_epoch($tm[1]);

        if ($isDstar) {
        // Header: "received RF header from VK3EI   /LINO to CQCQCQ"
        //         "received network header from VK3TEH  /9700 to CQCQCQ   via REF023 C"
        if (preg_match('/received (RF|network) header from (\S+)\s*\/(\S*)\s+to\s+(\S+(?:\s+[A-Z])?)(?:\s+via\s+(\S+(?:\s+[A-Z])?))?/', $line, $m)) {
            $call = trim($m[2]);
            $entry = array(
                'call' => $call,
                'sfx'  => trim($m[3]),
                'src'  => ($m[1] === 'RF') ? 'RF' : 'NET',
                'to'   => trim($m[4]),
                'time' => $when,
                'dur'  => null,
                'ber'  => null,
                'loss' => null,
            );
            $heard[] = $entry;
            $open[$call] = count($heard) - 1;
            if (isset($m[5]) && $m[5] !== '') {
                $lastVia = norm_target($m[5]);
                $lastViaTime = $when;
            }
            if ($debug) $dbg['hdr'][] = trim($line);
        }

        // End: "... end of transmission from VK3EI   /LINO to CQCQCQ  , 2.7 seconds, BER: 0.0%, RSSI: ..."
        //      network variant adds "x% packet loss,"
        elseif (preg_match('/received (?:RF|network) end of transmission from (\S+).*?([\d.]+) seconds(?:, (\d+)% packet loss)?(?:, BER: ([\d.]+)%)?/', $line, $m)) {
            $call = trim($m[1]);
            if (isset($open[$call])) {
                $i = $open[$call];
                $heard[$i]['dur']  = floatval($m[2]);
                if (isset($m[3]) && $m[3] !== '') $heard[$i]['loss'] = intval($m[3]);
                if (isset($m[4]) && $m[4] !== '') $heard[$i]['ber']  = floatval($m[4]);
                unset($open[$call]);
            }
            if ($debug) $dbg['end'][] = trim($line);
        }

        // Watchdog / lost: "... transmission lost from VK3EI ..."
        elseif (preg_match('/transmission lost from (\S+)/', $line, $m)) {
            unset($open[trim($m[1])]);
        }
        } // $isDstar

        elseif ($isYsf) {
        // "YSF, received network data from KE8ZKN     to DG-ID 0 at FCS002-90"
        // Unlike D-STAR there's no separate header/end-of-tx pair -- one
        // data line opens/refreshes the current burst, and the next
        // watchdog-expired line (below) closes it with a duration. The
        // callsign field sometimes carries a YSF-specific /SUFFIX or
        // -SUFFIX (not the same convention as D-STAR's module letter),
        // so it's kept as part of 'call' rather than split into 'sfx'.
        if (preg_match('/received network data from (\S+)\s+to DG-ID (\d+) at (\S+)/', $line, $m)) {
            $call = trim($m[1]);
            $entry = array(
                'call' => $call,
                'sfx'  => '',
                'src'  => 'NET',
                'to'   => 'DG-ID ' . $m[2],
                'time' => $when,
                'dur'  => null,
                'ber'  => null,
                'loss' => null,
            );
            $heard[] = $entry;
            $open['__ysf__'] = count($heard) - 1;
            $ysfVia = norm_target($m[3]);
            $ysfViaTime = $when;
            if ($debug) $dbg['ysf_hdr'][] = trim($line);
        }

        // "YSF, network watchdog has expired, 0.5 seconds, 0% packet loss, BER: 0.0%"
        elseif (preg_match('/network watchdog has expired, ([\d.]+) seconds(?:, (\d+)% packet loss)?(?:, BER: ([\d.]+)%)?/', $line, $m)) {
            if (isset($open['__ysf__'])) {
                $i = $open['__ysf__'];
                $heard[$i]['dur']  = floatval($m[1]);
                if (isset($m[2]) && $m[2] !== '') $heard[$i]['loss'] = intval($m[2]);
                if (isset($m[3]) && $m[3] !== '') $heard[$i]['ber']  = floatval($m[3]);
                unset($open['__ysf__']);
            }
            if ($debug) $dbg['ysf_end'][] = trim($line);
        }
        } // $isYsf

        elseif ($isDmr) {
        // UNVERIFIED against live traffic -- see the v1.3 header comment.
        // "DMR Slot 1, received RF voice header from N0CALL to TG 91"
        // "DMR Slot 1, received network voice header from N0CALL to TG 91"
        if (preg_match('/DMR Slot (\d+), received (RF|network) voice header from (\S+) to (TG\s+\d+|\S+)/', $line, $m)) {
            $call = trim($m[3]);
            $entry = array(
                'call' => $call,
                'sfx'  => '',
                'src'  => ($m[2] === 'RF') ? 'RF' : 'NET',
                'to'   => 'TS' . $m[1] . ' ' . norm_target($m[4]),
                'time' => $when,
                'dur'  => null,
                'ber'  => null,
                'loss' => null,
            );
            $heard[] = $entry;
            $open[$call] = count($heard) - 1;
            if ($debug) $dbg['dmr_hdr'][] = trim($line);
        }

        // "DMR Slot 1, received RF end of voice transmission from N0CALL, 4.5 seconds, BER: 0.0%, RSSI: ..."
        //  network variant adds "x% packet loss,"
        elseif (preg_match('/DMR Slot \d+, received (?:RF|network) end of voice transmission from (\S+).*?([\d.]+) seconds(?:, (\d+)% packet loss)?(?:, BER: ([\d.]+)%)?/', $line, $m)) {
            $call = trim($m[1]);
            if (isset($open[$call])) {
                $i = $open[$call];
                $heard[$i]['dur']  = floatval($m[2]);
                if (isset($m[3]) && $m[3] !== '') $heard[$i]['loss'] = intval($m[3]);
                if (isset($m[4]) && $m[4] !== '') $heard[$i]['ber']  = floatval($m[4]);
                unset($open[$call]);
            }
            if ($debug) $dbg['dmr_end'][] = trim($line);
        }
        } // $isDmr
    }
    if ($debug) $dbg['mmdvm_log'] = $mmlog;
} else {
    if ($debug) $dbg['mmdvm_log'] = 'NOT FOUND';
}

/* DMR shows numeric radio IDs in its log, not callsigns (unlike
 * D-STAR/YSF) -- resolve them against WPSD's own DMR ID database (the
 * same radioid.net snapshot the web dashboard already uses), synced
 * periodically to /usr/local/etc/DMRIds.dat as "ID<TAB>CALLSIGN<TAB>
 * NAME". Only greps for the specific IDs actually seen this request,
 * not the whole 300k+-line file into PHP memory -- cheap even on a
 * Pi 3B+. An ID with no match (not yet synced from the registry, or a
 * talkgroup/system ID rather than a personal one) is left showing as
 * the raw number, same as before this lookup existed -- not an error. */
$DMRIDDB = '/usr/local/etc/DMRIds.dat';
if (is_readable($DMRIDDB)) {
    $ids = array();
    foreach ($heard as $h) {
        if (ctype_digit($h['call'])) $ids[$h['call']] = true;
    }
    if ($ids) {
        $pattern = implode('|', array_map('preg_quote', array_keys($ids)));
        $cmd = 'grep -E ' . escapeshellarg('^(' . $pattern . ')\t') . ' ' . escapeshellarg($DMRIDDB) . ' 2>/dev/null';
        $rows = explode("\n", (string)shell_exec($cmd));
        $idToCall = array();
        foreach ($rows as $row) {
            $f = explode("\t", $row);
            if (count($f) >= 2 && $f[1] !== '') $idToCall[$f[0]] = trim($f[1]);
        }
        foreach ($heard as &$h) {
            if (isset($idToCall[$h['call']])) {
                $h['sfx']  = $h['call'];   // keep the raw ID visible as sfx, same slot D-STAR uses for its module suffix
                $h['call'] = $idToCall[$h['call']];
            }
        }
        unset($h);
        if ($debug) $dbg['dmr_id_lookups'] = $idToCall;
    }
}

/* YSF: YSFGateway's own log is authoritative ("Linked to FCS002-90",
 * "Closing YSF network connection" / "Unlinked"). Searched 14 days back so a
 * quiet reflector with no recent traffic still reads linked. */
if ($link['state'] === 'unknown') {
    $ysfgw = glob($LOGDIR . '/YSFGateway-*.log');
    if ($ysfgw) {
        sort($ysfgw);
        $ysfgw = array_slice($ysfgw, -14);
        $cmd = 'grep -hE ' . escapeshellarg('Linked to |Closing YSF network|Unlinked')
             . ' ' . implode(' ', array_map('escapeshellarg', $ysfgw)) . ' 2>/dev/null';
        foreach (explode("\n", (string)shell_exec($cmd)) as $line) {
            $when = null;
            if (preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/', $line, $tm)) $when = log_ts_to_epoch($tm[1]);
            if (preg_match('/Linked to (.+)$/i', $line, $m)) {
                $link = array('state' => 'linked', 'target' => norm_target($m[1]), 'since' => $when);
            } elseif (preg_match('/Closing YSF network connection|Unlinked/i', $line)) {
                $link = array('state' => 'unlinked', 'target' => '', 'since' => $when);
            }
            if ($debug && $line !== '') $dbg['link_line'] = 'YSFGateway: ' . trim($line);
        }
    }
}

/* Fallback / primary-for-YSF link source, in priority order:
 * 1. D-STAR gateway log (already set above if found)
 * 2. D-STAR MMDVM-header "via REFxxx X" fallback
 * 3. YSF MMDVM-data "at REFLECTOR" (no gateway-log equivalent exists) */
if ($link['state'] === 'unknown' && $lastVia !== '') {
    $link = array('state' => 'linked', 'target' => $lastVia, 'since' => $lastViaTime);
    if ($debug) $dbg['link_line'] = 'fallback: via ' . $lastVia . ' from MMDVM headers';
} elseif ($link['state'] === 'unknown' && $ysfVia !== '') {
    $link = array('state' => 'linked', 'target' => $ysfVia, 'since' => $ysfViaTime);
    if ($debug) $dbg['link_line'] = 'YSF: at ' . $ysfVia . ' from MMDVM data lines';
}

/* DMR: only checked if nothing above already found a real link, so this
 * can't override a genuine D-STAR/YSF result on a multi-mode hotspot.
 *
 * v1.3 shipped with only the failure case trusted, since no live
 * connection existed yet to confirm the success message -- that's now
 * confirmed against a real reconnect: "DMR+_IPSC2-ANDALUCIA, Logged
 * into the master successfully". Both the last login and the last
 * timeout are found, and whichever is more recent wins -- v1.3's bug
 * was trusting a stale timeout even after a *later* successful login
 * on a different network (a box that failed, then got reconfigured and
 * reconnected, kept showing 'unlinked' because the old timeout was
 * still within the 10-minute recency window). A stuck retry loop still
 * can't fake a login line, so this remains safe against that case. */
$dmrfiles = glob($LOGDIR . '/DMRGateway-*.log');
if ($dmrfiles) {
    sort($dmrfiles);
    $dmrfiles = array_slice($dmrfiles, -2);
    $filesArg = implode(' ', array_map('escapeshellarg', $dmrfiles));

    $cmd = 'grep -hE ' . escapeshellarg('Connection to the master has timed out')
         . ' ' . $filesArg . ' 2>/dev/null | tail -1';
    $lastTimeout = trim((string)shell_exec($cmd));
    $timeoutWhen = null;
    if ($lastTimeout !== '' && preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/', $lastTimeout, $tm)) {
        $timeoutWhen = log_ts_to_epoch($tm[1]);
    }

    $cmd = 'grep -hE ' . escapeshellarg('Logged into the master successfully')
         . ' ' . $filesArg . ' 2>/dev/null | tail -1';
    $lastLogin = trim((string)shell_exec($cmd));
    $loginWhen = null;
    $loginNet  = '';
    if ($lastLogin !== '' && preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.\d+)? (\S+), Logged/', $lastLogin, $lm)) {
        $loginWhen = log_ts_to_epoch($lm[1]);
        $loginNet  = norm_target(preg_replace('/^DMR\+?_?/i', '', $lm[2]));   // "IPSC2-ANDALUCIA" -> "ANDALUCIA"-ish, keep whatever's left
    }

    if ($link['state'] === 'unknown' && $loginWhen !== null && ($timeoutWhen === null || $loginWhen > $timeoutWhen)) {
        $link = array('state' => 'linked', 'target' => $loginNet, 'since' => $loginWhen);
        if ($debug) $dbg['link_line'] = trim($lastLogin) . ' (DMR: login is more recent than any timeout)';
    } elseif ($link['state'] === 'unknown' && $timeoutWhen !== null && (time() - $timeoutWhen) < 600) {
        $link = array('state' => 'unlinked', 'target' => '', 'since' => $timeoutWhen);
        if ($debug) $dbg['link_line'] = trim($lastTimeout) . ' (DMR: timeout is more recent than any login, and recent)';
    }
    if ($debug) $dbg['dmr_gw_files'] = $dmrfiles;
} else {
    if ($debug) $dbg['dmr_gw_files'] = 'NOT FOUND';
}

/* v1.7: plain MMDVMHost with a direct DMR master (no DMRGateway, so no
 * DMRGateway-*.log). MMDVMHost logs the same login / timeout lines in its own
 * log; failing that, network voice traffic heard in the last hour proves the
 * link is up. The name comes from the master address in /etc/mmdvmhost looked
 * up in Pi-Star's DMR_Hosts.txt (the bare address if it is not listed). */
if ($link['state'] === 'unknown' && !$dmrfiles && $mmlog !== null) {
    $dmrAddr = '';
    if (is_readable('/etc/mmdvmhost')) {
        $cfg = (string)file_get_contents('/etc/mmdvmhost');
        if (preg_match('/\[DMR Network\][^\[]*?^\s*Enable\s*=\s*1\b[^\[]*?^\s*Address\s*=\s*(\S+)/ms', $cfg, $cm)
            || preg_match('/\[DMR Network\][^\[]*?^\s*Address\s*=\s*(\S+)[^\[]*?^\s*Enable\s*=\s*1\b/ms', $cfg, $cm)) {
            $dmrAddr = $cm[1];
        }
    }
    if ($dmrAddr !== '') {
        $dmrName = $dmrAddr;
        if ($dmrAddr === '127.0.0.1' || $dmrAddr === 'localhost') {
            // DMRGateway in front: name the enabled upstream network instead
            $gwcfg = is_readable('/etc/dmrgateway') ? (string)file_get_contents('/etc/dmrgateway') : '';
            foreach (preg_split('/^\[/m', $gwcfg) as $blk) {
                if (strpos($blk, 'DMR Network') !== 0) continue;
                if (preg_match('/^\s*Enabled\s*=\s*1\s*$/m', $blk) && preg_match('/^\s*Name\s*=\s*(\S+)/m', $blk, $nm)) {
                    $dmrName = preg_replace('/^(DMR\+?|BM|TGIF)_/i', '', $nm[1]) ?: $nm[1];
                    break;
                }
            }
        }
        $hostsFile = '/usr/local/etc/DMR_Hosts.txt';
        if (is_readable($hostsFile)) {
            foreach (file($hostsFile, FILE_IGNORE_NEW_LINES) as $hl) {
                $hf = preg_split('/\s+/', trim($hl));
                if ($dmrName === $dmrAddr && $hl !== '' && $hl[0] !== '#' && isset($hf[3]) && $hf[3] === $dmrAddr) {
                    $dmrName = preg_replace('/^(DMR\+?|BM|TGIF)_/i', '', $hf[0]) ?: $hf[0];
                    break;
                }
            }
        }
        $mmfiles = glob($LOGDIR . '/MMDVM-*.log');
        sort($mmfiles);
        $mmArg = implode(' ', array_map('escapeshellarg', array_slice($mmfiles, -2)));
        $stamp = function ($pat) use ($mmArg) {
            $ln = trim((string)shell_exec('grep -hE ' . escapeshellarg($pat) . ' ' . $mmArg . ' 2>/dev/null | tail -1'));
            if ($ln !== '' && preg_match('/^[A-Z]: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/', $ln, $sm)) return log_ts_to_epoch($sm[1]);
            return null;
        };
        $mmLogin   = $stamp('DMR, Logged into the master successfully');
        $mmTimeout = $stamp('DMR, Connection to the master has timed out');
        $lastNet = 0;
        foreach ($heard as $h) if ($h['src'] === 'NET' && $h['time'] > $lastNet) $lastNet = $h['time'];
        if ($mmLogin !== null && ($mmTimeout === null || $mmLogin > $mmTimeout)) {
            $link = array('state' => 'linked', 'target' => $dmrName, 'since' => $mmLogin);
            if ($debug) $dbg['link_line'] = 'direct DMR: MMDVM log login';
        } elseif ($mmTimeout !== null && (time() - $mmTimeout) < 600 && $lastNet <= $mmTimeout) {
            $link = array('state' => 'unlinked', 'target' => '', 'since' => $mmTimeout);
            if ($debug) $dbg['link_line'] = 'direct DMR: recent MMDVM log timeout';
        } elseif ($lastNet > 0 && (time() - $lastNet) < 3600) {
            $link = array('state' => 'linked', 'target' => $dmrName, 'since' => $lastNet);
            if ($debug) $dbg['link_line'] = 'direct DMR: network traffic heard';
        }
        if ($debug) $dbg['dmr_direct'] = array('address' => $dmrAddr, 'name' => $dmrName);
    }
}

$resp['link'] = $link;

/* the label you typed, or (blank) whatever is linked */
$labelSet = trim((string)@file_get_contents($LABEL_FILE));
$resp['label'] = $labelSet !== '' ? $labelSet : ($link['state'] === 'linked' ? $link['target'] : '');
$resp['label_set'] = $labelSet;

/* De-duplicate by callsign, keep most recent, newest first */
$byCall = array();
foreach ($heard as $h) $byCall[$h['call']] = $h;     // later entries overwrite
$list = array_values($byCall);
usort($list, function ($a, $b) { return $b['time'] - $a['time']; });
$resp['lastheard'] = array_slice($list, 0, $MAX_HEARD);

/* Currently transmitting? (header seen with no end yet, within last 90 s).
 * Reads the call from $heard[$i], not the $open key -- YSF entries are
 * keyed by the '__ysf__' sentinel there, not a real callsign. */
$resp['tx_active'] = null;
foreach ($open as $i) {
    if ($resp['time'] - $heard[$i]['time'] < 90) {
        $resp['tx_active'] = array('call' => $heard[$i]['call'], 'src' => $heard[$i]['src']);
    }
}

if ($debug) $resp['debug'] = $dbg;

echo json_encode($resp, JSON_INVALID_UTF8_SUBSTITUTE | JSON_PARTIAL_OUTPUT_ON_ERROR);
