#!/bin/bash
# The installer's backup step and the package's removal script: a backup that does not complete stops
# install_automation_node_scripts.sh before anything is deployed and leaves no partial archive; a completed one is
# announced and kept, and holds of the provisioning web directory only what the installer overwrites;
# packaging/postremove.sh says "removed" on a removal only, never on an upgrade.
# Independent container — see tests/run_tests.sh.
# Tests-paths: install_automation_node_scripts.sh packaging/postremove.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit
_fail=0
fail() { echo "FAIL: $*"; _fail=1; }

echo test-node > /etc/hostname
export HOME=/root
_marker=/usr/local/lib/lab_creation/lab_creation.py

# A tar that writes part of the archive and fails the way an interrupted or out-of-space run does.
mkdir -p /tmp/fakebin
cat > /tmp/fakebin/tar <<'EOF'
#!/bin/bash
while (( $# )); do [[ "$1" == -*f ]] && { echo partial > "$2"; break; }; shift; done
echo "tar: Error is not recoverable: exiting now" >&2
exit 2
EOF
chmod +x /tmp/fakebin/tar

if PATH="/tmp/fakebin:${PATH}" _webui_mode=off bash install_automation_node_scripts.sh >/tmp/failed.log 2>&1
then
    fail "the installer went on after a backup that did not complete"
fi
grep -q "the backup did not complete" /tmp/failed.log || { cat /tmp/failed.log; fail "the failed backup is not reported"; }
grep -q "Backing up the existing installation to" /tmp/failed.log || fail "the backup is not announced before it starts"
[[ -e "${_marker}" ]] && fail "files were deployed although the backup failed"
compgen -G "/root/backups-install_automation_node_scripts-*.tar.xz" >/dev/null && fail "the partial archive was left behind"

_webui_mode=off bash install_automation_node_scripts.sh >/tmp/ok.log 2>&1 \
    || { tail -20 /tmp/ok.log; fail "the installer failed with a working backup"; }
grep -q "^Backup written: /root/backups-install_automation_node_scripts-" /tmp/ok.log || fail "the finished backup is not reported"
compgen -G "/root/backups-install_automation_node_scripts-*.tar.xz" >/dev/null || fail "no backup archive was written"
[[ -e "${_marker}" ]] || fail "nothing was deployed after a completed backup"

# A second run backs up the files the first one deployed, and nothing else of the web directory.
_www=/srv/www/htdocs/lab_creation
echo lab-data > "${_www}/cloud-init/node1_user-data"
echo media > "${_www}/install_iso/big.iso"
echo other > "${_www}/salt/not_shipped.sls"
rm -f /root/backups-install_automation_node_scripts-*.tar.xz
sleep 1
_webui_mode=off bash install_automation_node_scripts.sh >/tmp/again.log 2>&1 || fail "the second run failed"
_listing="$(tar -tJf /root/backups-install_automation_node_scripts-*.tar.xz 2>/dev/null)"
for _kept in srv/www/htdocs/lab_creation/combustion/template srv/www/htdocs/lab_creation/cloud-init/template_user-data \
             srv/www/htdocs/lab_creation/install_iso/template_autoyast usr/local/lib/lab_creation/lab_creation.py
do
    grep -qx "${_kept}" <<<"${_listing}" || fail "the backup lacks ${_kept}"
done
_state="$(ls templates/salt | head -1)"
grep -qx "srv/www/htdocs/lab_creation/salt/${_state}" <<<"${_listing}" || fail "the backup lacks the Salt state ${_state}"
for _left in node1_user-data big.iso not_shipped.sls
do
    grep -q "${_left}" <<<"${_listing}" && fail "the backup holds ${_left}, which the installer never overwrites"
done
[[ "$(cat "${_www}/install_iso/big.iso")" == "media" ]] || fail "the installer touched a file it does not own"

_webui_mode=off _backup=off bash install_automation_node_scripts.sh >/tmp/off.log 2>&1 || fail "the installer failed with _backup=off"
grep -q "Backing up" /tmp/off.log && fail "_backup=off still ran the backup"

for _arg in 0 remove purge ""
do
    bash packaging/postremove.sh ${_arg} | grep -q "package removed" || fail "postremove.sh says nothing on a removal ('${_arg}')"
done
for _arg in 1 2 upgrade
do
    [[ -z "$(bash packaging/postremove.sh "${_arg}")" ]] || fail "postremove.sh speaks on an upgrade ('${_arg}')"
done

(( _fail == 0 )) && echo "all installer-backup checks passed"
exit "${_fail}"
