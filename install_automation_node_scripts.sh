#!/bin/bash
# Part of lab-in-a-box, install the automation node scripts in their respective paths, etc..
# Author/s: Raul Mahiques
# License: GPLv3
#
#  This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with this program. If not, see <https://www.gnu.org/licenses/gpl-3.0.html>.




if [[ "$_scripts_path" != "" ]]
then
	cd "$_scripts_path" || exit
fi

# The provisioning templates deployed into the web directory: templates/<name> is served as
# /srv/www/htdocs/lab_creation/<name with its dots as slashes>.
_www_root=/srv/www/htdocs/lab_creation
_www_templates=(combustion.template ignition.template cloud-init.template_meta-data cloud-init.template_network-config
                cloud-init.template_network-config-dhcp cloud-init.template_network-config-dhcp-nomac
                cloud-init.template_user-data install_iso.template_autoyast install_iso.template_kickstart
                install_iso.template_preseed install_iso.template_autoinstall)

# Back up the existing installation first (_backup=off skips it — for callers such as an
# automated re-install on every deploy, which would otherwise leave one tarball per run in ~).
# Of the web directory only the files this script overwrites are kept (its templates and Salt
# states): the provisioning files of labs and the media stored there are never touched by it.
# Nothing is deployed unless the backup is complete: tar exits 0, or 1 when a file changed
# while it was read. Anything else, an interruption included, removes the partial archive
# and stops here.
if [[ "${_backup:-on}" != "off" ]]
then
_backup_file=~/"backups-install_automation_node_scripts-$(date +%s).tar.xz"
echo "Backing up the existing installation to ${_backup_file} before installing (skip with _backup=off)."
_backup_www=()
for i in "${_www_templates[@]/#/templates/}" templates/salt/*
do
  i="${i#templates/}"
  [[ "${i}" == salt/* ]] || i="${i//./\/}"
  [[ -e "${_www_root}/${i}" ]] && _backup_www+=("${_www_root}/${i}")
done
tar --ignore-failed-read -cJf "${_backup_file}" \
  /usr/local/lib/lab_creation/ \
  /usr/local/bin/ \
  /usr/share/lab_creation/templates/addons/ \
  /etc/lab_creation* \
  "${_backup_www[@]}" \
  /srv/www/lab-builder/
_backup_status=$?
if (( _backup_status > 1 ))
then
	rm -f "${_backup_file}"
	echo "ERROR: the backup did not complete (tar exit status ${_backup_status}), nothing was installed." >&2
	echo "Free space in ~ or fix the error above and run this again, or skip the backup with _backup=off." >&2
	exit 1
fi
echo "Backup written: ${_backup_file}"
fi

# scripts/ and libs/ Python files are pinned to python3.11 explicitly (the
# automation VM's default `python3` is 3.6, too old for this codebase) —
# refuse to deploy rather than install scripts that can't run.
# _python_bin overrides the interpreter on hosts that ship a newer Python but
# no python3.11 (e.g. SLES 16: python3.13) — the installed scripts' shebangs
# are rewritten to it below. Default unchanged: python3.11.
_python_bin="${_python_bin:-python3.11}"
if ! command -v "${_python_bin}" >/dev/null 2>&1
then
	echo "ERROR: ${_python_bin} is required (this project's Python code is pinned to python3.11; set _python_bin to use another interpreter) but was not found on PATH." >&2
	exit 1
fi

# Prints the short hash of the last commit that changed path $1 (relative to the repository root): from git, else from
# .lab-versions ("<hash> <path>" per line, written by setup_lab_automation.sh when it copies the tree without .git),
# else "unknown".
lab_version() {
	local _v
	_v=$(git log -1 --format='%h' -- "$1" 2>/dev/null)
	[[ -z "${_v}" && -f .lab-versions ]] && _v=$(awk -v p="$1" '$2 == p {print $1; exit}' .lab-versions)
	echo "${_v:-unknown}"
}

# True when $1 is a file this repository tracks, so the deploying loops below can leave a stray file alone. A tree
# without git (packaged by setup_lab_automation.sh, which writes .lab-versions instead) tracks nothing and deploys
# everything, as it always did: what is in such a tree was put there deliberately. LAB_DEPLOY_UNTRACKED=1 deploys an
# untracked file too, for working on an add-on before committing it.
_in_checkout=$(git rev-parse --is-inside-work-tree 2>/dev/null)
_skipped_untracked=()
deploy_this() {
	[[ "${_in_checkout}" == "true" ]] || return 0
	[[ "${LAB_DEPLOY_UNTRACKED:-}" == "1" ]] && return 0
	git ls-files --error-unmatch "$1" >/dev/null 2>&1 && return 0
	_skipped_untracked+=("$1")
	return 1
}

if [[ "$_templ_addons_loc" == "" ]]
then
	_templ_addons_loc=/usr/share/lab_creation/templates/addons/
fi


# create directories
mkdir -p "${_www_root}"/{combustion,ignition,cloud-init,salt,install_iso} ${_templ_addons_loc} /usr/local/lib/lab_creation/ &>/dev/null
# Explicit, not left to umask: confirmed live 2026-08-30 that this
# directory ended up 0700 on a real deployment, silently breaking the
# webui's Apache-mode CGI (runs as wwwrun, not root) for every request that
# imports anything from it (primary/api/discovery/apps/layers) —
# "ModuleNotFoundError: No module named 'apps'" even though the file was
# right there and world-readable itself, because wwwrun couldn't even
# traverse the directory to find it. Holds no secrets, just library code —
# safe to be world-readable/traversable regardless of the caller's umask.
chmod 0755 /usr/local/lib/lab_creation/

cp lab_creation.defaults /etc/lab_creation.defaults
chmod 0600 /etc/lab_creation.defaults


cp templates/lab_creation.cfg.example /etc/lab_creation.cfg.example
chmod 0600 /etc/lab_creation.cfg.example

# Shared core libs: libs/ holds the active Python modules (multi-KVM-host
# selection, pluggable VM backends, spacecmd_common.py, etc.) — one
# directory, one loop. Used to also carry the bash helpers install_ds389
# needed before it was ported to Python (2026-09-21); those were removed
# once nothing live sourced them any more (see legacy_bash.md).
for i in libs/*
do
    [[ -d "${i}" ]] && continue
    deploy_this "${i}" || continue
    cp "${i}" /usr/local/lib/lab_creation/
done

cp -R templates/addons/* ${_templ_addons_loc}/

# Schema versions of every configuration file and add-on, read by migrate_config.py and setup_lab.py (libs/migrations.py).
mkdir -p /usr/share/lab_creation/schemas
cp schemas/compatibility.json /usr/share/lab_creation/schemas/compatibility.json

# The image catalogue: what a product name in SOURCE_IMAGE is on each target (libs/image_catalogue.py). The operator's
# own additions go in /etc/lab_creation/images.yaml, whose keys images.yaml.example documents.
cp templates/images.json /usr/share/lab_creation/images.json
cp templates/images.yaml.example /usr/share/lab_creation/images.yaml.example

# What a lab's "location" is on each target (libs/locations.py): the operator's own file is
# /etc/lab_creation/locations.yaml, which locations.yaml.example documents.
cp templates/locations.yaml.example /usr/share/lab_creation/locations.yaml.example

# The example lab definitions, offered as starting points by setup_lab.py --list-examples and the lab-builder
# (libs/lab_examples.py). Only the definitions: examples/addons/ holds example add-on scripts, which are not
# installed. /etc/lab_creation/examples is this operator's own set, listed beside the shipped ones and never
# written by an install or an upgrade (lab_creation.cfg's EXAMPLE_LABS_DIR moves it elsewhere).
mkdir -p /usr/share/lab_creation/examples /etc/lab_creation/examples
for i in examples/*.json examples/*.json.template examples/*.yaml examples/*.yml
do
    [[ -f "${i}" ]] || continue
    deploy_this "${i}" || continue
    cp "${i}" /usr/share/lab_creation/examples/
done


# Add-ons: every install_<name> executable under scripts/, in any language,
# with or without a file extension. The extension is stripped, so each lands
# at /usr/local/bin/install_<name>, the name setup_lab.py's dispatch and the
# webui's discovery look up. When install_<name> exists both with and without
# an extension, the last in sorted order is deployed (libs/apps.addon_files()
# picks the same one). The version placeholder is stamped into text files only.
for i in scripts/install_*
do
        [[ -f "${i}" ]] || continue
        deploy_this "${i}" || continue
        _name="${i##*/}"
        _name="${_name%%.*}"
        _dst="/usr/local/bin/${_name}"
        cp "${i}" "${_dst}"
        if grep -Iq "__LABVERSION__" "${_dst}"
        then
            sed -i "s/__LABVERSION__/$(lab_version "${i}")/" "${_dst}"
        fi
        chmod 0755 "${_dst}"
done

# Orchestration: setup_lab.py/setup_vm.py/destroy_vm.py/destroy_lab.py. The
# .py suffix is KEPT here (unlike install_<addon> above): setup_lab.py does
# plain top-level `from destroy_vm import destroy_vm` / `from setup_vm
# import provision_vm`, which only resolves because these exact filenames
# exist alongside it.
for i in setup_lab.py setup_vm.py destroy_vm.py destroy_lab.py
do
    cp "scripts/${i}" "/usr/local/bin/${i}"
    sed -i "s/__LABVERSION__/$(lab_version "scripts/${i}")/" "/usr/local/bin/${i}"
    chmod 0755 "/usr/local/bin/${i}"
done

# Non-addon, non-orchestration tooling.
_TOOLING="pushDockerImage.sh lab_schema refresh_hypervisor_status.py setup_harvester_cluster.py build_lab_usb.py
setup_credentials.py vm_power.py check_addon.py migrate_config.py overlay_ctl.py check_lab.py estimate_lab_cost.py upgrade_lab_in_a_box build_man_pages.py
dns_sync.py reconcile_lab.py lab_watch.py lab_image.py"
for i in ${_TOOLING}
do
    cp "scripts/${i}" "/usr/local/bin/${i}"
    sed -i "s/__LABVERSION__/$(lab_version "scripts/${i}")/" "/usr/local/bin/${i}"
    chmod 0755 "/usr/local/bin/${i}"
done

# The lab-builder's root-side tools: lab-builder-helper (run by the web UI
# through sudo, see the webui section below) and lab-builder-passwd (logins).
cp scripts/lab_builder_helper.py /usr/local/sbin/lab-builder-helper
sed -i "s/__LABVERSION__/$(lab_version scripts/lab_builder_helper.py)/" /usr/local/sbin/lab-builder-helper
cp scripts/lab-builder-passwd /usr/local/sbin/lab-builder-passwd
chown root:root /usr/local/sbin/lab-builder-helper /usr/local/sbin/lab-builder-passwd
chmod 0755 /usr/local/sbin/lab-builder-helper /usr/local/sbin/lab-builder-passwd

# Point every installed Python script at _python_bin: a "python3" or "python3.11" interpreter line becomes
# "#!/usr/bin/env ${_python_bin}", so each runs where only _python_bin exists (a node with python3.13 alone).
for i in /usr/local/bin/install_* /usr/local/sbin/lab-builder-helper \
         $(printf '/usr/local/bin/%s ' setup_lab.py setup_vm.py destroy_vm.py destroy_lab.py ${_TOOLING})
do
    [[ -f "${i}" ]] && grep -Iq . "${i}" \
        && sed -i -E "1s@^#!/usr/bin/env python3(\.11)?\$@#!/usr/bin/env ${_python_bin}@" "${i}"
done

# Old bash orchestration binaries are fully superseded by the ones installed
# above — remove them so nothing can ever dispatch to a stale copy.
rm -f /usr/local/bin/setup_lab.sh /usr/local/bin/setup_vm.sh /usr/local/bin/destroy_vm.sh /usr/local/bin/destroy_lab.sh

# The libs/* loop above only copies what's currently in source — it never
# prunes a file that used to be there. lab_creation.bash/k8s_functions.bash/
# primary_functions.bash were removed from libs/ once install_ds389 (their
# last consumer) was ported to Python (2026-09-21); explicitly remove any
# already-deployed copies too, so a VM last deployed before this change
# doesn't keep carrying dead weight forever.
rm -f /usr/local/lib/lab_creation/lab_creation.bash /usr/local/lib/lab_creation/k8s_functions.bash /usr/local/lib/lab_creation/primary_functions.bash

# ── scheduled lab check ─────────────────────────────────────────────────────
# lab_watch.py walks the labs this node has deployed (/etc/lab_creation/labs,
# written by setup_lab.py) and brings each one's records back in line with what
# its providers report: a node whose public address changed over a stop/start is
# registered again, and one deleted outside this tooling comes off the registry.
# Enabled by default: the drift it repairs happens whether or not anybody is
# watching, and a lab whose DNS has gone stale looks broken rather than idle.
# Same systemd-then-cron.d fallback as the hypervisor status refresh above.
if [[ -x /usr/local/bin/lab_watch.py ]]
then
    if [[ -d /run/systemd/system ]]
    then
        cat > /etc/systemd/system/lab-watch.service << WATCHEOF
[Unit]
Description=Check every deployed lab against what its providers report
After=network-online.target named.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env ${_python_bin} /usr/local/bin/lab_watch.py --quiet
WATCHEOF
        cat > /etc/systemd/system/lab-watch.timer << WATCHEOF
[Unit]
Description=Periodic check of every deployed lab

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min
# A provider's address is not worth asking about to the second, and every lab on
# this node is checked in one run, so the runs are spread rather than aligned.
RandomizedDelaySec=2min

[Install]
WantedBy=timers.target
WATCHEOF
        systemctl daemon-reload
        systemctl enable --now lab-watch.timer \
            || echo "warning: lab-watch.timer could not be enabled — run 'lab_watch.py' periodically yourself"
    elif [[ -d /etc/cron.d ]]
    then
        echo "*/15 * * * * root /usr/bin/env ${_python_bin} /usr/local/bin/lab_watch.py --quiet" \
            > /etc/cron.d/lab-watch
        echo "  scheduled lab check installed via cron.d (every 15 min)"
    else
        echo "  no systemd or cron.d found — run 'lab_watch.py' periodically to keep each lab's DNS current"
    fi
fi

# Man pages for the commands installed above, generated from each command's own
# --help by scripts/build_man_pages.py (see its docstring for why they are
# generated rather than written a second time). Built from /usr/local/bin and
# /usr/local/sbin, so a page describes the command as it was just deployed,
# version line included. Non-fatal: a node with no man pages still works, and a
# missing page must not fail an install that otherwise succeeded.
if ! "${_python_bin}" /usr/local/bin/build_man_pages.py --installed \
        --output-dir /usr/local/share/man >/dev/null
then
    echo "WARNING: some man pages were not generated (see above) — the commands themselves are installed"
fi
# So `man setup_lab.py` works without the operator setting MANPATH: mandb/makewhatis
# indexes /usr/local/share/man when it is on the system's manpath, which it is by
# default on every distro this project targets.
command -v mandb >/dev/null 2>&1 && mandb -q /usr/local/share/man 2>/dev/null
command -v makewhatis >/dev/null 2>&1 && makewhatis /usr/local/share/man 2>/dev/null


for i in templates/salt/*
do
  deploy_this "${i}" || continue
  cp "${i}" "${_www_root}/salt/"
done

for i in "${_www_templates[@]}"
do
  cp "templates/${i}" "${_www_root}/${i//./\/}"
done



# ── Apache: install a config file, and act only on what changed ──────────────
# A redeploy restarts Apache only when it has to. `systemctl restart` closes the
# listening socket for the moment between stop and start, so every request that
# arrives in that window is refused — with the lab-builder polling its own API,
# a redeploy drops a couple of them for no reason. A changed config file needs
# only a graceful reload (in-flight requests finish, the socket stays open); a
# newly enabled module needs the real restart; an unchanged config needs
# neither.
_apache_reload=0            # a config file changed
_apache_restart=0           # a module was enabled: a reload would not load it

# Copy ${1} to ${2} only when it differs, and remember that the config changed.
_apache_install_conf() {
    if ! cmp -s "${1}" "${2}" 2>/dev/null
    then
        cp "${1}" "${2}" || return 1
        _apache_reload=1
    fi
}

# Remove ${1} if it is there, and remember that the config changed.
_apache_remove_conf() {
    if [[ -e "${1}" ]]
    then
        rm -f "${1}"
        _apache_reload=1
    fi
}

# Enable Apache module ${1} in /etc/sysconfig/apache2 if it is not already.
# Anchored on the APACHE_MODULES line and word-bounded: the file's own
# "## Default:" comment lists most of these names, so a plain match would skip
# a module that is commented about but not actually enabled.
_apache_enable_module() {
    if ! grep -q "^APACHE_MODULES=\".*\b${1}\b" /etc/sysconfig/apache2 2>/dev/null
    then
        sed -i "s/^APACHE_MODULES=\"\(.*\)\"/APACHE_MODULES=\"\1 ${1}\"/" /etc/sysconfig/apache2
        _apache_restart=1
    fi
}

# Check the whole Apache configuration before it is applied. A reload of an
# invalid configuration fails and leaves the service stuck reloading, and the
# restart that follows it would stop Apache altogether, so nothing is applied:
# the error is shown and the deploy stops with the running server untouched.
_apache_configtest() {
    local _ctl _out
    # SUSE's start_apache2 builds the module list from /etc/sysconfig/apache2
    # first, as the service itself does, so a module enabled by this deploy is
    # seen; a bare httpd -t there would miss it. Elsewhere apachectl or httpd.
    _ctl="$(command -v start_apache2 || command -v apachectl || command -v httpd)" || return 0
    if ! _out="$("${_ctl}" -t 2>&1)"
    then
        echo "ERROR: the Apache configuration is invalid, so it was not applied and the running server was left as it was:" >&2
        echo "${_out}" >&2
        exit 1
    fi
}

# Apply what the flags above call for to service ${1} (apache2 or httpd), and
# say what was done. A service that is not running is started, whatever changed. Before actually
# restarting/reloading (never for a no-op "nothing changed, already running"), the configuration is
# tested first: a deploy that writes an invalid Apache config must refuse to apply it, say so clearly
# (with Apache's own error), and leave whatever was already running untouched and still serving —
# never restart/reload into a config that would just fail to come back up.
_apache_apply() {
    if [[ ${_apache_restart} -eq 1 || ${_apache_reload} -eq 1 ]] || ! systemctl is-active --quiet "${1}" 2>/dev/null
    then
        _apache_configtest
    fi
    if [[ ${_apache_restart} -eq 1 ]] || ! systemctl is-active --quiet "${1}" 2>/dev/null
    then
        systemctl restart "${1}" 2>/dev/null || true
        echo "${1}: restarted"
    elif [[ ${_apache_reload} -eq 1 ]]
    then
        systemctl reload "${1}" 2>/dev/null || systemctl restart "${1}" 2>/dev/null || true
        echo "${1}: reloaded (configuration changed)"
    else
        echo "${1}: configuration unchanged, left running"
    fi
    _apache_reload=0
    _apache_restart=0
}

# A version predating lab_creation-ssl.conf (below) had lab-builder-ssl.conf open its own Listen
# directive, which collides with that config's own and stops Apache starting at all. Clean up any such
# stale copy BEFORE lab_creation-ssl.conf is ever installed/validated below — not inside the webui
# block further down, which runs too late to help the very first _apache_apply call in this script.
# The current lab-builder-ssl.conf opens no port of its own (it only redirects /lab-builder to HTTPS),
# so this always leaves it present and current, webui on or off; the later webui block reinstalls it
# (and lab-builder.conf, the actual /lab-builder routing) only when _webui_mode is not "off".
if [[ -d /etc/apache2/vhosts.d ]]
then
    _apache_remove_conf /etc/apache2/conf.d/lab-builder.conf
    _apache_remove_conf /etc/apache2/conf.d/lab-builder-ssl.conf
    _apache_install_conf webui/apache/lab-builder-ssl.conf /etc/apache2/vhosts.d/lab-builder-ssl.conf
    _apache_enable_module rewrite  # lab-builder-ssl.conf's RewriteEngine needs it, webui on or off
elif [[ -d /etc/httpd/conf.d ]]
then
    _apache_install_conf webui/apache/lab-builder-ssl.conf /etc/httpd/conf.d/lab-builder-ssl.conf
fi


# ── HTTPS for the provisioning web server ────────────────────────────────────
# Apache serves /srv/www/htdocs (provisioning files, helm, lab-builder) on port
# 80 and, through templates/apache/lab_creation-ssl.conf, on port 443 with a
# self-signed certificate. The certificate is generated once at
# /etc/lab_creation/tls/{cert,key}.pem and never regenerated while present; an
# existing /etc/lab-builder/tls certificate is reused. Its names are the
# hostname from /etc/hostname plus the addresses in _tls_ips (default: the
# output of `hostname -I`). Lab VMs use HTTPS without verifying it by default,
# see libs/provisioning.py.
_tls_dir=/etc/lab_creation/tls
_tls_cert="${_tls_dir}/cert.pem"
_tls_key="${_tls_dir}/key.pem"
mkdir -p "${_tls_dir}"
if [[ ! -f "${_tls_cert}" || ! -f "${_tls_key}" ]]
then
    if [[ -f /etc/lab-builder/tls/cert.pem && -f /etc/lab-builder/tls/key.pem ]]
    then
        cp /etc/lab-builder/tls/cert.pem "${_tls_cert}"
        cp /etc/lab-builder/tls/key.pem "${_tls_key}"
    elif command -v openssl &>/dev/null
    then
        _tls_name="$(cat /etc/hostname 2>/dev/null)"
        _tls_name="${_tls_name:-$(hostname -f 2>/dev/null || hostname)}"
        _tls_san="DNS:${_tls_name},DNS:${_tls_name%%.*}"
        for _ip in ${_tls_ips:-$(hostname -I 2>/dev/null)}
        do
            _tls_san="${_tls_san},IP:${_ip}"
        done
        openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
            -subj "/CN=${_tls_name}" -addext "subjectAltName=${_tls_san}" \
            -addext "basicConstraints=critical,CA:FALSE" -addext "extendedKeyUsage=serverAuth" \
            -keyout "${_tls_key}" -out "${_tls_cert}" &>/dev/null
    else
        echo "ERROR: openssl is required to generate the HTTPS certificate in ${_tls_dir}" >&2
        exit 1
    fi
fi
chmod 0600 "${_tls_key}"
chmod 0644 "${_tls_cert}"

# lab_creation-ssl.conf opens port 443. Before it existed, lab-builder-ssl.conf
# opened it, and Apache refuses a second Listen on the same port, so a server
# deployed back then gets the current lab-builder-ssl.conf (no Listen) first.
# The lab-builder section below installs that same file again, unchanged.
for _lb_ssl_conf in /etc/apache2/vhosts.d/lab-builder-ssl.conf /etc/httpd/conf.d/lab-builder-ssl.conf
do
    if [[ -f "${_lb_ssl_conf}" ]] && grep -q "^[[:space:]]*Listen[[:space:]]" "${_lb_ssl_conf}"
    then
        _apache_install_conf webui/apache/lab-builder-ssl.conf "${_lb_ssl_conf}"
    fi
done

if [[ -d /etc/apache2/vhosts.d ]]          # SLES / openSUSE
then
    _apache_install_conf templates/apache/lab_creation-ssl.conf /etc/apache2/vhosts.d/lab_creation-ssl.conf
    _apache_enable_module ssl
    _apache_apply apache2
elif [[ -d /etc/httpd/conf.d ]]            # RHEL family (needs the mod_ssl package)
then
    if [[ -f /etc/httpd/conf.d/ssl.conf ]]
    then
        sed '/^<IfDefine !SSL>$/,/^<\/IfDefine>$/d' templates/apache/lab_creation-ssl.conf > "${_tmp_ssl_conf:=/tmp/lab_creation-ssl.conf.$$}"
        _apache_install_conf "${_tmp_ssl_conf}" /etc/httpd/conf.d/lab_creation-ssl.conf
        rm -f "${_tmp_ssl_conf}"
    else
        _apache_install_conf templates/apache/lab_creation-ssl.conf /etc/httpd/conf.d/lab_creation-ssl.conf
    fi
    _apache_apply httpd
fi


# ── lab-builder web UI ────────────────────────────────────────────────────────
# Static single-page app + one CGI endpoint, normally served by Apache at
# /lab-builder/. Auto-detects the scripts (/usr/local/bin) and libs
# (/usr/local/lib/lab_creation) installed above; saved labs go under
# /srv/www/lab-builder/labs.
#
# _webui_mode selects how (or whether) it's deployed:
#   apache   (default, unchanged from before) — Apache + mod_cgi, as above.
#   service  — runs webui/run-local.py (the zero-dependency stdlib server,
#              no Apache/CGI needed at all) as a persistent background
#              process. Managed via systemd when the target has it
#              (checked by the presence of /run/systemd/system — the
#              standard, documented way to detect a systemd-booted system —
#              not just by whether a `systemctl` binary happens to exist);
#              otherwise via a small init-system-independent control script
#              (/usr/local/bin/lab-builder-ctl, start/stop/restart/status
#              over a plain PID file). Either way the actual serving process
#              is the same run-local.py; only how it's started/stopped
#              differs.
#   off      — skip webui deployment entirely.
# _webui_port — port for "service" mode only (default 8677).
# _webui_tls  — HTTPS by default ("1", the default) or plain HTTP only ("0").
#               When on, the lab-builder uses the certificate generated above
#               (/etc/lab_creation/tls), and Apache mode redirects
#               http://<automation-vm>/lab-builder/ to HTTPS. Self-signed means
#               browsers warn on the first visit.
if [[ "${_webui_mode:-apache}" != "off" && -d webui ]]
then
    _lb_root=/srv/www/lab-builder
    mkdir -p "${_lb_root}/labs" &>/dev/null

    _lb_tls_cert=""
    _lb_tls_key=""
    if [[ "${_webui_tls:-1}" != "0" ]]
    then
        _lb_tls_cert="${_tls_cert}"
        _lb_tls_key="${_tls_key}"
    fi
    _lb_scheme="http"
    [[ -n "${_lb_tls_cert}" ]] && _lb_scheme="https"

    # Refresh the app dirs in place, keeping existing labs/ intact: copy over them, then drop whatever the source no
    # longer has. Deleting each tree first (rm -rf + cp -r) left a window of the whole copy in which Apache had no
    # cgi-bin/labbuilder.py, so every /lab-builder/api and /lab-builder/admin call answered 404 mid-deploy.
    for _d in htdocs cgi-bin lib
    do
        mkdir -p "${_lb_root}/${_d}"
        cp -R "webui/${_d}/." "${_lb_root}/${_d}/"
        while read -r _rel
        do
            [[ -e "webui/${_d}/${_rel}" ]] || rm -rf "${_lb_root:?}/${_d}/${_rel}"
        done < <(cd "${_lb_root}/${_d}" && find . -mindepth 1 -printf '%P\n')
    done
    cp webui/run-local.py "${_lb_root}/"
    cp webui/README.md "${_lb_root}/" 2>/dev/null || true
    chmod 0755 "${_lb_root}/cgi-bin/labbuilder.py" "${_lb_root}/run-local.py"

    # version-stamp the deployed files (same as the scripts above)
    _lb_ver=$(lab_version webui)
    grep -rl '__LABVERSION__' "${_lb_root}" 2>/dev/null | while read -r _f
    do
        sed -i "s/__LABVERSION__/${_lb_ver}/g" "${_f}"
    done

    # Logins for the server actions (Save to server, saved labs, credentials,
    # Create lab): /etc/lab-builder/htpasswd, managed with lab-builder-passwd.
    # It starts empty, so those actions stay locked until a user is added.
    # The web server's group reads it (Apache Basic auth and the CGI).
    _lb_web_user=""
    for _u in wwwrun apache www-data
    do
        id "${_u}" &>/dev/null && { _lb_web_user="${_u}"; break; }
    done
    _lb_web_group=root
    if [[ "${_webui_mode:-apache}" != "service" && -n "${_lb_web_user}" ]]
    then
        # The group Apache runs as (SLES: www in uid.conf), else the user's own group.
        _lb_web_group=$(awk '$1 == "Group" {print $2; exit}' /etc/apache2/uid.conf /etc/httpd/conf/httpd.conf 2>/dev/null)
        [[ -n "${_lb_web_group}" ]] || _lb_web_group=$(id -gn "${_lb_web_user}")
    fi
    install -d -m 0750 -o root -g "${_lb_web_group}" /etc/lab-builder
    [[ -f /etc/lab-builder/htpasswd ]] || install -m 0640 -o root -g "${_lb_web_group}" /dev/null /etc/lab-builder/htpasswd
    chgrp "${_lb_web_group}" /etc/lab-builder/htpasswd
    install -d -m 0700 -o root -g root /var/lib/lab-builder /var/lib/lab-builder/jobs

    # Who may use the server actions, as opposed to who can log in (webui/lib/admin.py's authorized()). It stays
    # ABSENT by default, which keeps the behaviour an install has always had: a local lab-builder-passwd account
    # is authorized and nothing else is. It matters once an identity provider is in front, because that
    # authenticates its whole directory — see the SSO example installed next to it, which is an example only and
    # activates nothing. The web server's group reads this file; only root writes it.
    install -m 0644 -o root -g root webui/apache/lab-builder-sso.conf.example \
        /etc/lab-builder/lab-builder-sso.conf.example

    if [[ "${_webui_mode:-apache}" == "service" ]]
    then
        _lb_port="${_webui_port:-8677}"

        # Control script: does the actual start/stop/restart/status work,
        # independent of any init system. This is what always runs the
        # server; systemd (when present) just becomes another caller of it.
        cat > /usr/local/bin/lab-builder-ctl << CTLEOF
#!/bin/bash
# Start/stop/restart/status for the lab-builder web UI's standalone server.
# Used directly on systems with no systemd; on systemd systems the
# lab-builder.service unit runs run-local.py itself (see below) and this
# script is kept only as a manual fallback/diagnostic tool.
_lb_root="${_lb_root}"
_lb_port="${_lb_port}"
_lb_scheme="${_lb_scheme}"
export LABBUILDER_TLS_CERT="${_lb_tls_cert}"
export LABBUILDER_TLS_KEY="${_lb_tls_key}"
export LABBUILDER_OUTPUT_DIR="\${_lb_root}/labs"
_lb_pidfile=/run/lab-builder.pid
_lb_logfile=/var/log/lab-builder.log

case "\$1" in
  start)
    if [[ -f "\$_lb_pidfile" ]] && kill -0 "\$(cat "\$_lb_pidfile")" 2>/dev/null
    then
        echo "lab-builder already running (pid \$(cat "\$_lb_pidfile"))"
        exit 0
    fi
    nohup python3 "\${_lb_root}/run-local.py" "\${_lb_port}" >>"\$_lb_logfile" 2>&1 &
    echo \$! > "\$_lb_pidfile"
    echo "lab-builder started (pid \$!) -> \${_lb_scheme}://<automation-vm>:\${_lb_port}/"
    ;;
  stop)
    if [[ -f "\$_lb_pidfile" ]]
    then
        kill "\$(cat "\$_lb_pidfile")" 2>/dev/null
        rm -f "\$_lb_pidfile"
        echo "lab-builder stopped"
    else
        echo "lab-builder is not running (no pidfile)"
    fi
    ;;
  restart)
    "\$0" stop
    sleep 1
    "\$0" start
    ;;
  status)
    if [[ -f "\$_lb_pidfile" ]] && kill -0 "\$(cat "\$_lb_pidfile")" 2>/dev/null
    then
        echo "lab-builder running (pid \$(cat "\$_lb_pidfile"))"
    else
        echo "lab-builder not running"
        exit 1
    fi
    ;;
  *)
    echo "Usage: \$0 {start|stop|restart|status}"
    exit 1
    ;;
esac
CTLEOF
        chmod 0755 /usr/local/bin/lab-builder-ctl

        if [[ -d /run/systemd/system ]]
        then
            # systemd present: run run-local.py directly under systemd
            # (native, gets proper logging/Restart=/boot persistence) rather
            # than wrapping the control script.
            cat > /etc/systemd/system/lab-builder.service << UNITEOF
[Unit]
Description=lab-builder web UI (standalone, no Apache)
After=network.target

[Service]
Type=simple
Environment=LABBUILDER_TLS_CERT=${_lb_tls_cert}
Environment=LABBUILDER_TLS_KEY=${_lb_tls_key}
Environment=LABBUILDER_OUTPUT_DIR=${_lb_root}/labs
ExecStart=/usr/bin/env python3 ${_lb_root}/run-local.py ${_lb_port}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNITEOF
            systemctl daemon-reload
            systemctl enable --now lab-builder.service
            echo "lab-builder web UI installed as a systemd service -> ${_lb_scheme}://<automation-vm>:${_lb_port}/"
            echo "  manage it with: systemctl {start|stop|restart|status} lab-builder"
        else
            # No systemd on this target — start it now via the plain
            # control script. There is no single reliable way to hook every
            # possible non-systemd init system for boot-persistence, so this
            # only starts it for the current session; re-run
            # 'lab-builder-ctl start' (e.g. from whatever startup mechanism
            # this system does use) to have it survive a reboot.
            /usr/local/bin/lab-builder-ctl start
            echo "  no systemd detected — managed via: lab-builder-ctl {start|stop|restart|status}"
            echo "  (add that to your system's own boot mechanism for it to survive a reboot)"
        fi
    else
        # Apache (wwwrun) must be able to write generated labs
        chown -R wwwrun "${_lb_root}/labs" 2>/dev/null || true

        # The CGI runs lab-builder-helper as root through sudo, and nothing else.
        if [[ -n "${_lb_web_user}" ]] && command -v visudo &>/dev/null
        then
            printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/lab-builder-helper\n' "${_lb_web_user}" > /etc/sudoers.d/lab-builder.new
            chmod 0440 /etc/sudoers.d/lab-builder.new
            if visudo -cf /etc/sudoers.d/lab-builder.new &>/dev/null
            then
                mv -f /etc/sudoers.d/lab-builder.new /etc/sudoers.d/lab-builder
            else
                rm -f /etc/sudoers.d/lab-builder.new
                echo "WARNING: sudoers rule for lab-builder-helper rejected by visudo; credentials and Create lab will not work" >&2
            fi
        else
            echo "WARNING: no web server user or no sudo; the lab-builder's credentials and Create lab will not work" >&2
        fi

        if [[ -d /etc/apache2/vhosts.d ]]          # SLES / openSUSE
        then
            # conf.d is included from default-server.conf, before vhosts.d. A copy left there by an older install
            # declares "Alias /lab-builder" first, and first match wins, so /lab-builder/admin and /lab-builder/api
            # map into htdocs and answer 404 however current the vhosts.d config is.
            _apache_remove_conf /etc/apache2/conf.d/lab-builder.conf
            _apache_remove_conf /etc/apache2/conf.d/lab-builder-ssl.conf
            _apache_install_conf webui/apache/lab-builder.conf /etc/apache2/vhosts.d/lab-builder.conf
            # the modules this needs: cgid, Basic auth and expires always,
            # rewrite for the HTTPS redirect unless _webui_tls=0.
            _needed_modules="cgid auth_basic authn_file authz_user expires"
            if [[ -n "${_lb_tls_cert}" ]]
            then
                _apache_install_conf webui/apache/lab-builder-ssl.conf /etc/apache2/vhosts.d/lab-builder-ssl.conf
                _needed_modules="${_needed_modules} rewrite"
            else
                _apache_remove_conf /etc/apache2/vhosts.d/lab-builder-ssl.conf
            fi
            for _mod in ${_needed_modules}
            do
                _apache_enable_module "${_mod}"
            done
            _apache_apply apache2
            echo "lab-builder web UI installed -> ${_lb_scheme}://<automation-vm>/lab-builder/"
            echo "  add a login for its server actions with: lab-builder-passwd <user>"
            echo "  single sign-on (OIDC/SAML) instead of local logins: see /etc/lab-builder/lab-builder-sso.conf.example"
            [[ -n "${_lb_tls_cert}" ]] && echo "  (also reachable, and redirected to, from http://<automation-vm>/lab-builder/ — self-signed cert, browsers will warn once)"
        elif [[ -d /etc/httpd/conf.d ]]            # RHEL family
        then
            _apache_install_conf webui/apache/lab-builder.conf /etc/httpd/conf.d/lab-builder.conf
            if [[ -n "${_lb_tls_cert}" ]]
            then
                _apache_install_conf webui/apache/lab-builder-ssl.conf /etc/httpd/conf.d/lab-builder-ssl.conf
            else
                _apache_remove_conf /etc/httpd/conf.d/lab-builder-ssl.conf
            fi
            _apache_apply httpd
            echo "lab-builder web UI installed -> ${_lb_scheme}://<automation-vm>/lab-builder/"
        else
            echo "webui copied to ${_lb_root}, but no Apache config dir found; configure manually (see README.webui.md), or set _webui_mode=service to skip Apache entirely"
        fi
    fi

    # ── hypervisor status snapshot (feeds the status panel + live SOURCE_IMAGE
    # dropdown) ──────────────────────────────────────────────────────────────
    # refresh_hypervisor_status.py runs as root on a schedule — unlike the
    # CGI (which never runs anything privileged, see lab-builder.conf's
    # header), it SSHes to the hypervisor using root's own key to build a
    # non-secret JSON snapshot at ${_lb_root}/status.json; the webui only
    # ever reads that file. One synchronous run now so the panel isn't empty
    # immediately after install; systemd timer when available, else cron.d.
    if [[ -x /usr/local/bin/refresh_hypervisor_status.py ]]
    then
        LABBUILDER_STATUS_FILE="${_lb_root}/status.json" /usr/local/bin/refresh_hypervisor_status.py \
            || echo "warning: initial hypervisor-status refresh failed (webui status panel will be empty until it succeeds — check /etc/lab_creation.cfg and SSH access to the hypervisor)"

        if [[ -d /run/systemd/system ]]
        then
            cat > /etc/systemd/system/lab-builder-status.service << STATUSEOF
[Unit]
Description=Refresh lab-builder's hypervisor status snapshot

[Service]
Type=oneshot
Environment=LABBUILDER_STATUS_FILE=${_lb_root}/status.json
ExecStart=/usr/bin/env python3 /usr/local/bin/refresh_hypervisor_status.py
STATUSEOF
            cat > /etc/systemd/system/lab-builder-status.timer << STATUSEOF
[Unit]
Description=Periodic refresh of lab-builder's hypervisor status snapshot

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
STATUSEOF
            systemctl daemon-reload
            systemctl enable --now lab-builder-status.timer
        elif [[ -d /etc/cron.d ]]
        then
            echo "*/5 * * * * root LABBUILDER_STATUS_FILE=${_lb_root}/status.json /usr/bin/env python3 /usr/local/bin/refresh_hypervisor_status.py" \
                > /etc/cron.d/lab-builder-status
            echo "  hypervisor status refresh scheduled via cron.d (every 5 min)"
        else
            echo "  no systemd or cron.d found — run 'refresh_hypervisor_status.py' manually/periodically to keep the webui status panel current"
        fi
    fi
fi


# ── MCP (Model Context Protocol) endpoint ──────────────────────────────────────
# Lets an MCP client (an LLM agent) drive lab-in-a-box. Off by default
# (_mcp_mode:-off) — this is real new capability that can trigger real
# deploy/destroy once MCP_ALLOW_MUTATIONS is also set in lab_creation.cfg,
# so it isn't turned on for every automation VM just because this script
# ran. Runs as its own root-owned process directly on this host — NOT
# containerized (that was the original design, reverted after live-testing
# on 2026-08-29: its mutating tools need full, unsandboxed host access —
# virsh/virt-install, and DNS record management, which reads/writes BIND's
# local zone files and restarts the local named service directly, with no
# remote/SSH equivalent since BIND already runs on this same host — see
# mcp_server.py's own module docstring). Separate from the webui's
# Apache-user CGI regardless (see mcp_server.py's docstring for why that
# separation matters). Its own third-party Python deps (mcp/uvicorn — the
# only third-party deps anywhere in this otherwise stdlib-only project)
# live in a dedicated venv so they stay isolated from the rest of the
# system's Python environment even without a container.
# _mcp_mode  — "off" (default) or "on".
if [[ "${_mcp_mode:-off}" != "off" && -d mcp ]]
then
    if ! command -v python3.11 &>/dev/null
    then
        echo "python3.11 not found — skipping the MCP endpoint (install python3.11 and re-run with _mcp_mode=on to enable it)"
    else
        # mTLS CA + server cert, generated once (idempotent — never
        # regenerated if already present), mirroring the webui's own
        # self-signed-cert pattern above. Client certs are issued on demand
        # via lab-mcp-issue-client-cert, signed by this same CA.
        mkdir -p /etc/lab-mcp/tls
        if [[ ! -f /etc/lab-mcp/tls/ca.crt || ! -f /etc/lab-mcp/tls/ca.key ]]
        then
            if command -v openssl &>/dev/null
            then
                openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
                    -subj "/CN=lab-mcp-ca" \
                    -keyout /etc/lab-mcp/tls/ca.key \
                    -out /etc/lab-mcp/tls/ca.crt &>/dev/null
                chmod 0600 /etc/lab-mcp/tls/ca.key
                chmod 0644 /etc/lab-mcp/tls/ca.crt
            else
                echo "openssl not found — cannot generate the MCP CA; skipping the MCP endpoint"
            fi
        fi
        if [[ -f /etc/lab-mcp/tls/ca.crt && -f /etc/lab-mcp/tls/ca.key \
              && ( ! -f /etc/lab-mcp/tls/server.crt || ! -f /etc/lab-mcp/tls/server.key ) ]]
        then
            openssl req -newkey rsa:2048 -nodes \
                -subj "/CN=$(hostname -f 2>/dev/null || hostname)" \
                -keyout /etc/lab-mcp/tls/server.key \
                -out /tmp/lab-mcp-server.csr &>/dev/null
            openssl x509 -req -in /tmp/lab-mcp-server.csr \
                -CA /etc/lab-mcp/tls/ca.crt -CAkey /etc/lab-mcp/tls/ca.key -CAcreateserial \
                -days 3650 -out /etc/lab-mcp/tls/server.crt &>/dev/null
            rm -f /tmp/lab-mcp-server.csr
            chmod 0600 /etc/lab-mcp/tls/server.key
            chmod 0644 /etc/lab-mcp/tls/server.crt
        fi

        if [[ -f /etc/lab-mcp/tls/ca.crt && -f /etc/lab-mcp/tls/server.crt ]]
        then
            cp mcp/lab-mcp-issue-client-cert /usr/local/bin/
            chmod 0755 /usr/local/bin/lab-mcp-issue-client-cert

            mkdir -p /var/log/lab-mcp /root/.lab-builder/labs

            # Dedicated venv for mcp/uvicorn — created once, reused after
            # (idempotent, mirrors the webui/DNS cert-generation pattern
            # above: skip work already done rather than redo it every run).
            if [[ ! -d /etc/lab-mcp/venv ]]
            then
                python3.11 -m venv /etc/lab-mcp/venv
            fi
            /etc/lab-mcp/venv/bin/pip install --quiet "mcp==2.1.1" uvicorn \
                || echo "pip install failed in /etc/lab-mcp/venv — MCP endpoint not deployed"

            if [[ -x /etc/lab-mcp/venv/bin/python3.11 ]]
            then
                mkdir -p /usr/local/lib/lab_creation
                cp mcp/mcp_server.py /usr/local/lib/lab_creation/mcp_server.py
                chmod 0755 /usr/local/lib/lab_creation/mcp_server.py
                sed -i "s/__LABVERSION__/$(lab_version mcp/mcp_server.py)/" \
                    /usr/local/lib/lab_creation/mcp_server.py

                if [[ -d /run/systemd/system ]]
                then
                    cat > /etc/systemd/system/lab-mcp.service << UNITEOF
[Unit]
Description=lab-in-a-box MCP (Model Context Protocol) endpoint
After=network.target named.service

[Service]
Type=simple
ExecStart=/etc/lab-mcp/venv/bin/python3.11 /usr/local/lib/lab_creation/mcp_server.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNITEOF
                    systemctl daemon-reload
                    systemctl enable lab-mcp.service &>/dev/null
                    systemctl restart lab-mcp.service \
                        || echo "failed to start lab-mcp.service — check 'journalctl -u lab-mcp.service'"
                else
                    # No systemd: same plain-control-script fallback pattern
                    # as lab-builder-ctl above — starts it for this session
                    # only; re-run 'lab-mcp-ctl start' from whatever this
                    # system's own boot mechanism is for it to survive a
                    # reboot.
                    cat > /usr/local/bin/lab-mcp-ctl << CTLEOF
#!/bin/bash
# Start/stop/restart/status for the MCP endpoint's standalone server.
_mcp_pidfile=/run/lab-mcp.pid
_mcp_logfile=/var/log/lab-mcp/server.log

case "\$1" in
  start)
    if [[ -f "\$_mcp_pidfile" ]] && kill -0 "\$(cat "\$_mcp_pidfile")" 2>/dev/null
    then
        echo "lab-mcp already running (pid \$(cat "\$_mcp_pidfile"))"
        exit 0
    fi
    nohup /etc/lab-mcp/venv/bin/python3.11 /usr/local/lib/lab_creation/mcp_server.py >>"\$_mcp_logfile" 2>&1 &
    echo \$! > "\$_mcp_pidfile"
    echo "lab-mcp started (pid \$!)"
    ;;
  stop)
    if [[ -f "\$_mcp_pidfile" ]]
    then
        kill "\$(cat "\$_mcp_pidfile")" 2>/dev/null
        rm -f "\$_mcp_pidfile"
        echo "lab-mcp stopped"
    else
        echo "lab-mcp is not running (no pidfile)"
    fi
    ;;
  restart)
    "\$0" stop
    sleep 1
    "\$0" start
    ;;
  status)
    if [[ -f "\$_mcp_pidfile" ]] && kill -0 "\$(cat "\$_mcp_pidfile")" 2>/dev/null
    then
        echo "lab-mcp running (pid \$(cat "\$_mcp_pidfile"))"
    else
        echo "lab-mcp not running"
        exit 1
    fi
    ;;
  *)
    echo "Usage: \$0 {start|stop|restart|status}"
    exit 1
    ;;
esac
CTLEOF
                    chmod 0755 /usr/local/bin/lab-mcp-ctl
                    /usr/local/bin/lab-mcp-ctl restart
                    echo "  no systemd detected — managed via: lab-mcp-ctl {start|stop|restart|status}"
                    echo "  (add that to your system's own boot mechanism for it to survive a reboot)"
                fi
                echo "  MCP endpoint listening (mTLS) — issue a client cert with: lab-mcp-issue-client-cert <name>"
                echo "  Mutating tools (deploy/rebuild/destroy) stay disabled until MCP_ALLOW_MUTATIONS=true is set in /etc/lab_creation.cfg"
            fi
        fi
    fi
fi

# What was left behind, and how to deploy it anyway. A file that is not in the repository is usually a leftover of
# earlier work, and deploying it means setup_lab and the web UI offer it as if it were part of the project.
if [[ ${#_skipped_untracked[@]} -gt 0 ]]
then
    echo
    echo "Not deployed, because this checkout does not track them (${#_skipped_untracked[@]} file(s)):"
    printf '  %s\n' "${_skipped_untracked[@]}"
    echo "  Commit them, delete them, or re-run with LAB_DEPLOY_UNTRACKED=1 to deploy them as well."
fi
