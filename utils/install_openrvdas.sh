#!/bin/bash -e

# OpenRVDAS is available as open source under the MIT License at
#   https:/github.com/oceandatatools/openrvdas
#
# This script installs and configures OpenRVDAS to run.  It should
# take a (relatively) clean Linux/MacOS installation and install and
# configure all the components to run the full OpenRVDAS system. It
# may be run as any user with sudo privileges; it will invoke sudo
# internally for operations that require elevated permissions.
#
# INVOCATION
#
# Option 1 - run directly from a local clone:
#
#   git clone https://github.com/oceandatatools/openrvdas
#   cd openrvdas
#   bash utils/install_openrvdas.sh
#
# Option 2 - download and run without cloning first. Must use 'bash',
# not 'sh', as the script uses bash-specific syntax. Note: piping
# directly to bash (curl ... | bash) does NOT work because bash reads
# ahead from stdin, making interactive prompts unreliable. Download
# the script first, then run it:
#
#   curl -fsSL https://raw.githubusercontent.com/oceandatatools/openrvdas/dev/utils/install_openrvdas.sh -o /tmp/install_openrvdas.sh
#   bash /tmp/install_openrvdas.sh
#
# If it is run from inside a clone named openrvdas, it offers the
# clone's parent directory as the install root, which makes that clone
# the installation. When that isn't already the default, it says so,
# and what it means for the clone.
#
# It should be re-run after 'git pull' to pick up new dependencies,
# updated config templates, or service definition changes. Ordinary
# code edits (Python files, YAML configs) do not require re-running
# the script — just restart the relevant supervisor processes.
#
# The script has been designed to be idempotent, that is, it can be
# run over again with no ill effects.
#
# If you have selected "yes" to running OpenRVDAS as a service then,
# once this script has completed, you should be able to point a
# browser to http://[hostname] and see the OpenRVDAS control
# console.
#
# If you selected "no" when asked whether to run OpenRVDAS as a
# service on boot, you will need to manually start the servers:
#
#   supervisorctl start all
#
# Regardless, running
#
#   supervisorctl status
#
# should show you which services are running.
#
# This script has been tested on a variety of architectures and operating
# systems, but not exhaustively. Bug reports, and even better, bug
# fixes, will be greatly appreciated.

PREFERENCES_FILE='.install_openrvdas_preferences'

# Define this here, even though it's just for MacOS, so that it's defined
# when it's referenced down in install_prereqs, and doesn't have to
# be defined twice.

###########################################################################
###########################################################################
function exit_gracefully {
    echo Exiting.

    # Try deactivating virtual environment, if it's active
    if [ -n "$VIRTUAL_ENV" ]; then
        # Check if the deactivate function or command is available
        if command -v deactivate >/dev/null 2>&1; then
            echo "Deactivating current virtual environment: $VIRTUAL_ENV"
            deactivate
        fi
    fi
    # 'return' only exits the immediate function, so callers nested inside
    # other functions would silently continue. Use 'exit' unconditionally so
    # errors always stop the script regardless of call depth.
    exit 1
}

#########################################################################
#########################################################################
# Return a normalized yes/no for a value
yes_no() {
    QUESTION=$1
    DEFAULT_ANSWER=$2

    while true; do
        read -p "$QUESTION ($DEFAULT_ANSWER) " yn
        case $yn in
            [Yy]* )
                YES_NO_RESULT=yes
                break;;
            [Nn]* )
                YES_NO_RESULT=no
                break;;
            "" )
                YES_NO_RESULT=$DEFAULT_ANSWER
                break;;
            * ) echo "Please answer yes or no.";;
        esac
    done
}

###########################################################################
###########################################################################
# Print the value of field $1 in /etc/os-release, without its quotes.
function os_release_field {
    sed -n "s/^$1=//p" /etc/os-release | tr -d "\"'"
}

###########################################################################
###########################################################################
# Tell git that the OpenRVDAS checkout $1 and its submodules are safe to
# use when they belong to another user: the end of this script hands them
# to RVDAS_USER, and FIPS systems complain otherwise. Names the paths
# rather than '*', which installers before #792 added and which turns
# git's ownership check off for every repository the user touches; a
# wildcard left by one of them is removed.
function git_trust_openrvdas_dirs {
    local dir
    for dir in "$1" "$1/web_backend" "$1/web_frontend"; do
        if ! git config --global --get-all safe.directory 2>/dev/null | grep -qxF "$dir"; then
            git config --global --add safe.directory "$dir"
        fi
    done
    if git config --global --get-all safe.directory 2>/dev/null | grep -qxF '*'; then
        echo "Removing safe.directory '*' from your global git config: an earlier"
        echo "version of this installer added it, and it turns off git's ownership"
        echo "check for every repository, not just this one."
        git config --global --unset-all safe.directory '^\*$' || true
    fi
}

###########################################################################
###########################################################################
# Arguments for the pip a new venv starts with. Before pip 24.2, pip
# checked certificates against only its own bundled list, so a site whose
# proxy replaces HTTPS certificates couldn't reach PyPI even with the
# proxy's certificate in the system store. Point that first pip at the
# system store; once upgraded, pip reads it by itself. Nothing is printed
# if PIP_CERT is already set, or where there's no bundle file (macOS).
function pip_bootstrap_cert_args {
    if [ -n "${PIP_CERT:-}" ]; then
        return
    fi
    local bundle
    for bundle in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt; do
        if [ -r "$bundle" ]; then
            echo "--cert $bundle"
            return
        fi
    done
}

# What to do when pip can't reach PyPI. Installers before #792 passed
# --trusted-host, which skipped certificate checks altogether.
function pip_failure_hint {
    echo
    echo "ERROR: pip couldn't install from PyPI (see above). If this machine reaches"
    echo "the internet through a proxy that replaces HTTPS certificates, add the"
    echo "proxy's certificate to the system store (update-ca-trust on RHEL-family"
    echo "systems, update-ca-certificates on Debian/Ubuntu), or point pip at a"
    echo "bundle that includes it before re-running this script:"
    echo "    export PIP_CERT=/path/to/bundle.pem"
}

###########################################################################
###########################################################################
# Put the file $1, just generated, in place as $2. A rerun used to replace
# $2 without a word, losing anything a site had changed in it (#816, #791).
# Now, if $2 exists and differs from what this run generated, the old one
# is kept as $2.<timestamp>.bak first, with a note saying so and naming $3,
# the local file where site-specific changes belong: the generated file
# reads it, and this script never writes it. $4, if given, is the mode for
# the installed file and the backup, e.g. 640 for one holding a password.
function install_generated_file {
    local new=$1 target=$2 local_file=$3 mode=$4
    if [ -e "$target" ] && ! cmp -s "$new" "$target"; then
        local backup
        backup="$target.$(date +%Y%m%d-%H%M%S).bak"
        cp -p "$target" "$backup"
        if [ -n "$mode" ]; then
            chmod "$mode" "$backup"
        fi
        echo "NOTE: replacing $target, which differs from what this run generates"
        echo "      (it was edited, or this version generates it differently)."
        echo "      The previous version is saved as $backup."
        echo "      Put site-specific changes in $local_file, which reruns leave alone."
    fi
    mv "$new" "$target"
    if [ -n "$mode" ]; then
        chmod "$mode" "$target"
    fi
}

###########################################################################
###########################################################################
function get_os_type {
    if [[ `uname -s` == 'Darwin' ]];then
        OS_TYPE=MacOS
        OS_VERSION=`uname -p`
        if [[ $HARDWARE_VERSION == 'arm' ]];then
            echo
            echo "WARNING: detected MacOS ARM architecture. Will install Rosetta emulator and"
            echo "rerun this script emulating X86 architecture."
            echo
            read -p "Hit return to continue or Ctrl-C to exit. " DUMMY_VAR
            echo
            softwareupdate --install-rosetta --agree-to-license

            # Recursively run this script, but now as X86_64
            THIS_SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
            arch -x86_64 /bin/bash $THIS_SCRIPT_PATH

            # Exit quietly after recursive run
            return 1 2> /dev/null || exit 1  # exit correctly if sourced/bashed
        fi

    elif [[ `uname -s` == 'Linux' ]];then
        # Identify the distribution from /etc/os-release. OS_TYPE picks the
        # package manager family (Ubuntu: apt, CentOS: dnf/yum); OS_DISTRO
        # and OS_VERSION (the major version) are what check_os_supported
        # compares with its floors. Derivatives are handled as the
        # distribution they name in ID_LIKE. See issue #722.
        OS_ID=$(os_release_field ID)
        OS_ID_LIKE=$(os_release_field ID_LIKE)
        OS_NAME=$(os_release_field PRETTY_NAME)
        OS_VERSION_ID=$(os_release_field VERSION_ID)
        OS_VERSION=${OS_VERSION_ID%%.*}

        case "$OS_ID" in
            ubuntu|debian|raspbian)
                OS_DISTRO=$OS_ID ;;
            rhel|centos|rocky|almalinux)
                OS_DISTRO=rhel ;;
            *)
                # Linux Mint is Ubuntu-based; LMDE also says ID=linuxmint,
                # but is Debian-based and numbered differently.
                if [ "$OS_ID" == 'linuxmint' ] && [[ " $OS_ID_LIKE " == *" ubuntu "* ]]; then
                    OS_DISTRO=linuxmint
                elif [[ " $OS_ID_LIKE " == *" ubuntu "* ]]; then
                    OS_DISTRO=ubuntu-like
                elif [[ " $OS_ID_LIKE " == *" debian "* ]]; then
                    OS_DISTRO=debian-like
                elif [[ " $OS_ID_LIKE " == *" rhel "* ]] || [[ " $OS_ID_LIKE " == *" centos "* ]]; then
                    OS_DISTRO=rhel-like
                else
                    echo "Sorry - unknown Linux variant: ${OS_NAME:-unnamed}"
                    exit_gracefully
                fi
                ;;
        esac

        if [ "$OS_DISTRO" == 'rhel' ] || [ "$OS_DISTRO" == 'rhel-like' ]; then
            OS_TYPE=CentOS
        else
            OS_TYPE=Ubuntu
        fi
    else
        echo Unknown OS type: `uname -s`
        exit_gracefully
    fi
}

###########################################################################
###########################################################################
# Refuse releases that are too old, and accept newer ones - including
# releases that came out after this script was written. Each distribution
# has a floor, its oldest supported release, and the newest release it has
# been tested on:
#   - Below the floor there's no packaged Python 3.11, which OpenRVDAS
#     requires (requires-python in pyproject.toml). RHEL 8 could install
#     python3.11, but its SQLite 3.26 is too old for any Django 5.x. See #716.
#   - Above the newest tested release, the install goes ahead with a notice;
#     find_python still checks that Python 3.11+ is available.
# Derivatives (OS_DISTRO *-like) have no floor, since their version numbers
# aren't their base distribution's; find_python is their only check.
# See issue #722. Issue #721 is about noticing when a new release breaks.
function check_os_supported {
    local floor newest_tested
    case "$OS_DISTRO" in
        ubuntu)           floor=22; newest_tested=26 ;;
        linuxmint)        floor=22; newest_tested=22 ;;
        debian|raspbian)  floor=12; newest_tested=13 ;;
        rhel)             floor=9;  newest_tested=10 ;;
        '')               return ;;  # MacOS
        *)
            echo "NOTE: OpenRVDAS hasn't been tested on ${OS_NAME}; installing it as"
            echo "for ${OS_DISTRO%-like}, its base distribution."
            return
            ;;
    esac

    # A release with no numeric VERSION_ID (e.g. Debian testing) is newer
    # than any numbered one.
    if [[ "$OS_VERSION" =~ ^[0-9]+$ ]] && [ "$OS_VERSION" -lt "$floor" ]; then
        echo "Sorry - OpenRVDAS requires Python 3.11 or newer, which ${OS_NAME} doesn't provide."
        echo "Supported Linux versions are Ubuntu 22.04 and later, Debian 12 and later"
        echo "(including Raspberry Pi OS bookworm), Linux Mint 22 and later, and"
        echo "RHEL/Rocky/AlmaLinux 9 and later."
        exit_gracefully
    fi
    if ! [[ "$OS_VERSION" =~ ^[0-9]+$ ]] || [ "$OS_VERSION" -gt "$newest_tested" ]; then
        echo "NOTE: OpenRVDAS hasn't been tested on ${OS_NAME} yet; continuing."
    fi
}

###########################################################################
###########################################################################
function verify_existing_filename {
    FILENAME_PROMPT=$1
    EXISTING_FILENAME=$2
    while true; do
        # Check if the file exists
        if [ -f "$EXISTING_FILENAME" ]; then
            break  # Exit the loop if the file is found
        else
            echo "File '$EXISTING_FILENAME' not found. Please try again."
            read -p "$FILENAME_PROMPT" EXISTING_FILENAME

        fi
    done
}

###########################################################################
###########################################################################
function verify_new_filename {
    FILENAME_PROMPT=$1
    NEW_FILENAME=$2

    while true; do
        # Check if the directory exists
        dir=$(dirname "$NEW_FILENAME")
        if [ ! -d "$dir" ]; then
            echo "Directory '$dir' does not exist for path '$NEW_FILENAME'. Please try again."
            read -p "$FILENAME_PROMPT" NEW_FILENAME
            continue  # Skip the rest of the loop and prompt again
        fi

          # Check if the file already exists
        if [ -e "$NEW_FILENAME" ]; then
            read -p "File '$NEW_FILENAME' already exists. Overwrite? (y/n): " answer
            case $answer in
                [Yy]* ) break;;  # Break the loop if the user agrees to overwrite
                [Nn]* )
                    read -p "$FILENAME_PROMPT" NEW_FILENAME
                    continue;;  # Continue the loop if the user does not want to overwrite
                * ) echo "Please answer yes or no.";;
            esac
        else
            break  # File does not exist and can be created, exit loop
        fi
    done
}

###########################################################################
###########################################################################
# Read any pre-saved default variables from file
function set_default_variables {
    # Defaults that will be overwritten by the preferences file, if it
    # exists.
    DEFAULT_HOSTNAME=$HOSTNAME
    DEFAULT_INSTALL_ROOT=/opt
    #DEFAULT_HTTP_PROXY=proxy.lmg.usap.gov:3128 #$HTTP_PROXY
    DEFAULT_HTTP_PROXY=$http_proxy

    DEFAULT_OPENRVDAS_REPO=https://github.com/oceandatatools/openrvdas
    DEFAULT_OPENRVDAS_BRANCH=master

    DEFAULT_NONSSL_SERVER_PORT=80
    DEFAULT_SSL_SERVER_PORT=443

    DEFAULT_USE_SSL=no
    DEFAULT_HAVE_SSL_CERTIFICATE=no
    DEFAULT_SSL_CRT_LOCATION=${DEFAULT_INSTALL_ROOT}/openrvdas/openrvdas.crt
    DEFAULT_SSL_KEY_LOCATION=${DEFAULT_INSTALL_ROOT}/openrvdas/openrvdas.key

    if [ "${OS_TYPE:-}" == 'MacOS' ]; then
        DEFAULT_RVDAS_USER=${SUDO_USER:-$USER}
    else
        DEFAULT_RVDAS_USER=rvdas
    fi

    # Whether to activate the venv from the RVDAS user's login script. An
    # activated venv takes over python/pip for everything that user does,
    # so only default to yes for a dedicated service account - on MacOS the
    # RVDAS user is the account the installer is being run from.
    if [ "${OS_TYPE:-}" == 'MacOS' ]; then
        DEFAULT_ACTIVATE_VENV_ON_LOGIN=no
    else
        DEFAULT_ACTIVATE_VENV_ON_LOGIN=yes
    fi

    DEFAULT_INSTALL_FIREWALLD=no
    DEFAULT_INSTALL_UFW=no
    DEFAULT_OPENRVDAS_AUTOSTART=yes

    DEFAULT_INSTALL_SIMULATE_NBP=no
    DEFAULT_RUN_SIMULATE_NBP=no

    # Port the CachedDataServer listens on. Internal: browsers reach the CDS
    # through nginx at <server>/cds-ws, never on this port directly. Worth
    # changing only if something else on the machine already uses 8766.
    DEFAULT_CACHED_DATA_SERVER_PORT=8766

    # Whether the CachedDataServer accepts connections from other machines,
    # or only from this one (it's reached through nginx either way). Settled
    # after the preferences file is read.
    DEFAULT_CDS_ALLOW_REMOTE=

    DEFAULT_UI_TYPE=django
    DEFAULT_EXPOSE_API_DOCS=no
    DEFAULT_WEB_ADMIN_USER=

    # Rotation for the stderr of the services supervisord runs. Per-logger
    # stderr is rotated separately by logger_manager - see its
    # --stderr_max_bytes / --stderr_backup_count.
    DEFAULT_STDERR_LOGFILE_MAXBYTES=10000000   # 10M
    DEFAULT_STDERR_LOGFILE_MAXBACKUPS=100

    # Whether logger_manager saves automatic config snapshots, and where
    # (--snapshot_dir). Both are settled after the preferences file is read.
    DEFAULT_LOGGER_MANAGER_SNAPSHOTS=
    DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR=

    DEFAULT_SUPERVISORD_WEBINTERFACE=no
    DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH=no
    DEFAULT_SUPERVISORD_WEBINTERFACE_PORT=9001

    # Read in the preferences file, if it exists, to overwrite the defaults.
    if [ -e $PREFERENCES_FILE ]; then
        echo
        echo "#####################################################################"
        echo Reading pre-saved defaults from "$PREFERENCES_FILE"
        source $PREFERENCES_FILE
    fi

    # Preferences saved by v2.7.0rc2-rc4 have a snapshot directory but no
    # yes/no: a directory that was set there meant yes. Otherwise, no.
    if [ -z "$DEFAULT_LOGGER_MANAGER_SNAPSHOTS" ]; then
        if [ -n "$DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR" ]; then
            DEFAULT_LOGGER_MANAGER_SNAPSHOTS=yes
        else
            DEFAULT_LOGGER_MANAGER_SNAPSHOTS=no
        fi
    fi
    DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR=${DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR:-/var/log/openrvdas/snapshots}

    # Before #748 the CachedDataServer always listened on all interfaces.
    # Preferences saved then have no setting for it, so an existing install
    # keeps that behavior by default (loggers on other machines may rely on
    # it); new installs accept connections from this machine only.
    if [ -z "$DEFAULT_CDS_ALLOW_REMOTE" ]; then
        if [ -e $PREFERENCES_FILE ]; then
            DEFAULT_CDS_ALLOW_REMOTE=yes
        else
            DEFAULT_CDS_ALLOW_REMOTE=no
        fi
    fi
}

###########################################################################
###########################################################################
# Save defaults in a preferences file for the next time we run.
function save_default_variables {
    cat > $PREFERENCES_FILE <<EOF
# Defaults written by/to be read by install_openrvdas.sh

DEFAULT_HOSTNAME=$HOSTNAME
DEFAULT_INSTALL_ROOT=$INSTALL_ROOT

#DEFAULT_HTTP_PROXY=proxy.lmg.usap.gov:3128 #$HTTP_PROXY
DEFAULT_HTTP_PROXY=$HTTP_PROXY

DEFAULT_OPENRVDAS_REPO=$OPENRVDAS_REPO
DEFAULT_OPENRVDAS_BRANCH=$OPENRVDAS_BRANCH

DEFAULT_NONSSL_SERVER_PORT=$NONSSL_SERVER_PORT
DEFAULT_SSL_SERVER_PORT=$SSL_SERVER_PORT

DEFAULT_USE_SSL=$USE_SSL
DEFAULT_HAVE_SSL_CERTIFICATE=$HAVE_SSL_CERTIFICATE
DEFAULT_SSL_CRT_LOCATION=$SSL_CRT_LOCATION
DEFAULT_SSL_KEY_LOCATION=$SSL_KEY_LOCATION

DEFAULT_RVDAS_USER=$RVDAS_USER
DEFAULT_ACTIVATE_VENV_ON_LOGIN=$ACTIVATE_VENV_ON_LOGIN

DEFAULT_INSTALL_FIREWALLD=$INSTALL_FIREWALLD
DEFAULT_INSTALL_UFW=$INSTALL_UFW
DEFAULT_OPENRVDAS_AUTOSTART=$OPENRVDAS_AUTOSTART

DEFAULT_CACHED_DATA_SERVER_PORT=$CACHED_DATA_SERVER_PORT
DEFAULT_CDS_ALLOW_REMOTE=$CDS_ALLOW_REMOTE

DEFAULT_UI_TYPE=$UI_TYPE
DEFAULT_EXPOSE_API_DOCS=$EXPOSE_API_DOCS
DEFAULT_WEB_ADMIN_USER=$WEB_ADMIN_USER

DEFAULT_INSTALL_SIMULATE_NBP=$INSTALL_SIMULATE_NBP
DEFAULT_RUN_SIMULATE_NBP=$RUN_SIMULATE_NBP

DEFAULT_STDERR_LOGFILE_MAXBYTES=$STDERR_LOGFILE_MAXBYTES
DEFAULT_STDERR_LOGFILE_MAXBACKUPS=$STDERR_LOGFILE_MAXBACKUPS

DEFAULT_LOGGER_MANAGER_SNAPSHOTS=$LOGGER_MANAGER_SNAPSHOTS
DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR=$LOGGER_MANAGER_SNAPSHOT_DIR

DEFAULT_SUPERVISORD_WEBINTERFACE=$SUPERVISORD_WEBINTERFACE
DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH=$SUPERVISORD_WEBINTERFACE_AUTH
DEFAULT_SUPERVISORD_WEBINTERFACE_PORT=$SUPERVISORD_WEBINTERFACE_PORT
EOF
}

###########################################################################
###########################################################################
# Set hostname
function set_hostname {
    HOSTNAME=$1

    # If we're on MacOS
    if [ $OS_TYPE == 'MacOS' ]; then
        echo Not changing hostname on MacOS
        #sudo scutil --set HostName $HOSTNAME
        #sudo scutil --set LocalHostName $HOSTNAME
        #sudo scutil --set ComputerName $HOSTNAME
        #dscacheutil -flushcache
        return

    # If we're on CentOS/RHEL
    elif [ $OS_TYPE == 'CentOS' ]; then
        sudo hostnamectl set-hostname $HOSTNAME
        echo "HOSTNAME=$HOSTNAME" | sudo tee /etc/sysconfig/network > /dev/null || echo "Unable to update /etc/sysconfig/network"

    # Ubuntu/Debian
    elif [ $OS_TYPE == 'Ubuntu' ]; then
        sudo hostnamectl set-hostname $HOSTNAME
        echo $HOSTNAME | sudo tee /etc/hostname > /dev/null || echo "Unable to update /etc/hostname"
    fi

    ETC_HOSTS_LINE="127.0.1.1	$HOSTNAME"
    if grep -q "$ETC_HOSTS_LINE" /etc/hosts ; then
        echo Hostname already in /etc/hosts
    else
        echo Skipping adding to /etc/hosts
        echo "$ETC_HOSTS_LINE" | sudo tee -a /etc/hosts > /dev/null || echo "Unable to update /etc/hosts"
    fi
}

###########################################################################
###########################################################################
# Create user
function create_user {
    RVDAS_USER=$1

    echo Checking if user $RVDAS_USER exists yet
    if id -u $RVDAS_USER > /dev/null; then
        echo User "$RVDAS_USER" exists
    else
        # MacOS
        if [ $OS_TYPE == 'MacOS' ]; then
          echo No such pre-existing user: $RVDAS.
          echo On MacOS, must install for pre-existing user.
          exit_gracefully

        # CentOS/RHEL
        elif [ $OS_TYPE == 'CentOS' ]; then
            echo Creating $RVDAS_USER
            sudo adduser $RVDAS_USER
            sudo passwd $RVDAS_USER

        # Ubuntu/Debian
        elif [ $OS_TYPE == 'Ubuntu' ]; then
              echo Creating $RVDAS_USER
              sudo adduser --gecos "" $RVDAS_USER
        fi
    fi

    # Set up user permissions, whether or not pre-existing.
    # For MacOS we don't change anything
    if [ $OS_TYPE == 'CentOS' ]; then
        sudo usermod -a -G tty $RVDAS_USER
        sudo usermod -a -G wheel $RVDAS_USER

    # Ubuntu/Debian
    elif [ $OS_TYPE == 'Ubuntu' ]; then
          sudo usermod -a -G tty $RVDAS_USER
          sudo usermod -a -G dialout $RVDAS_USER
          sudo usermod -a -G sudo $RVDAS_USER
    fi
}

###########################################################################
###########################################################################
# Add venv activation to the OpenRVDAS user's login script, so that they
# don't have to source it by hand every time they log in.
#
# Note that nothing in a running OpenRVDAS depends on this: every program
# supervisord runs invokes the venv's binaries by their absolute paths.
# This is purely a convenience for humans at a shell prompt.
#
# Expect the following shell variables to be appropriately set:
# RVDAS_USER - valid username
# INSTALL_ROOT - path where openrvdas/ is found
function add_venv_to_login_script {
    VENV_ACTIVATE=${INSTALL_ROOT}/openrvdas/venv/bin/activate
    VENV_MARKER="# Added by OpenRVDAS installer"

    # Which file to append to depends on the user's login shell: zsh never
    # reads .bashrc, and MacOS accounts default to zsh. Look the shell and
    # home directory up rather than assuming, because the RVDAS user is
    # often one that predates this install.
    if [ $OS_TYPE == 'MacOS' ]; then
        RVDAS_SHELL=$(dscl . -read /Users/${RVDAS_USER} UserShell 2>/dev/null | awk '{print $2}')
        RVDAS_HOME=$(dscl . -read /Users/${RVDAS_USER} NFSHomeDirectory 2>/dev/null | awk '{print $2}')
    else
        RVDAS_SHELL=$(getent passwd ${RVDAS_USER} | cut -d: -f7)
        RVDAS_HOME=$(getent passwd ${RVDAS_USER} | cut -d: -f6)
    fi

    if [ -z "$RVDAS_HOME" ]; then
        echo "Unable to find home directory for $RVDAS_USER; skipping."
        echo "To activate the venv by hand: source ${VENV_ACTIVATE}"
        return
    fi

    case "$RVDAS_SHELL" in
        *zsh)
            LOGIN_SCRIPT=${RVDAS_HOME}/.zshrc ;;
        *bash)
            LOGIN_SCRIPT=${RVDAS_HOME}/.bashrc ;;
        *)
            echo "Don't know the login script for shell '${RVDAS_SHELL}'; skipping."
            echo "To activate the venv by hand: source ${VENV_ACTIVATE}"
            return ;;
    esac

    # The installer runs as a user with sudo rather than as root, and the
    # RVDAS user's home is often closed to it (mode 0700 on RHEL-family
    # systems, 0750 on Ubuntu), so look at and write the login script as
    # $RVDAS_USER. Otherwise the checks below can't see the file, and every
    # rerun appends another copy of the activation.
    if [ "$RVDAS_USER" == "${SUDO_USER:-$USER}" ]; then
        AS_RVDAS_USER=""
    else
        AS_RVDAS_USER="sudo -u $RVDAS_USER"
    fi

    # Already pointing at this venv? Nothing to do. If a previous install
    # left a line pointing somewhere else, say so rather than adding a
    # second activation or quietly rewriting a file we don't own.
    if $AS_RVDAS_USER test -f "$LOGIN_SCRIPT"; then
        if $AS_RVDAS_USER grep -qF "$VENV_ACTIVATE" "$LOGIN_SCRIPT"; then
            echo "$LOGIN_SCRIPT already activates ${VENV_ACTIVATE}"
            return
        fi
        if $AS_RVDAS_USER grep -qF "$VENV_MARKER" "$LOGIN_SCRIPT"; then
            echo "WARNING: $LOGIN_SCRIPT already has an OpenRVDAS venv line"
            echo "pointing at a different install. Leaving it alone - remove it"
            echo "by hand if you want ${VENV_ACTIVATE} activated instead."
            return
        fi
    fi

    # The 'case' guard keeps this to interactive shells: bash also reads
    # .bashrc for the likes of 'ssh host command', and those shouldn't have
    # their python swapped out from under them. The -f test keeps a moved or
    # rebuilt venv from producing an error on every single login.
    # A quoted string rather than a heredoc: the bash 3.2 that MacOS ships
    # can't parse a heredoc containing ';;' inside a command substitution.
    VENV_SNIPPET="
${VENV_MARKER} - activate the OpenRVDAS virtual environment
case \$- in *i*)
    [ -f ${VENV_ACTIVATE} ] && . ${VENV_ACTIVATE} ;;
esac"

    echo "Adding OpenRVDAS venv activation to $LOGIN_SCRIPT"
    # Writing as $RVDAS_USER also keeps a created-on-demand login script
    # from ending up owned by whoever ran the install.
    echo "$VENV_SNIPPET" | $AS_RVDAS_USER tee -a "$LOGIN_SCRIPT" > /dev/null
}

# Function to check if Command Line Tools are installed
function is_xcode_installed {
    # Check if a valid developer directory is found using xcode-select -p
    if xcode-select -p &>/dev/null; then
        # Check if the directory actually exists and is executable
        if [ -d "$(xcode-select -p)" ] && [ -x "$(xcode-select -p)" ]; then
            return 0 # Installed
        fi
    fi
    return 1 # Not installed
}

###########################################################################
###########################################################################
# Install and configure required packages
function install_prereqs {

    # MacOS
    if [ $OS_TYPE == 'MacOS' ]; then
        # Loop until the Xcode tools are installed
        if is_xcode_installed; then
            echo "Xcode Command Line Tools already installed"
        fi
        while ! is_xcode_installed; do
            echo "Installing the Xcode Command Line Tools..."
            # Request installation (this brings up a GUI prompt)
            xcode-select --install

            echo " "
            read -p "After the Xcode installation completes, please press ENTER to continue..."
            echo " "
        done

        # Determine Homebrew prefix from architecture. Abort on unknown
        # architectures rather than guessing a prefix that may be wrong.
        ARCHITECTURE=$(uname -m)
        if [ "$ARCHITECTURE" = "arm64" ]; then
            HOMEBREW_PREFIX='/opt/homebrew'
        elif [ "$ARCHITECTURE" = "x86_64" ]; then
            HOMEBREW_PREFIX='/usr/local'
        else
            echo "ERROR: Unsupported architecture '$ARCHITECTURE'. Cannot determine Homebrew prefix."
            exit_gracefully
        fi

        # Install Homebrew using the official installer, downloaded first
        # to avoid the curl|bash stdin problem. NONINTERACTIVE=1 suppresses
        # all prompts.
        if [ -f "${HOMEBREW_PREFIX}/bin/brew" ]; then
            echo "Homebrew already installed"
        else
            echo "Installing Homebrew..."
            HOMEBREW_INSTALL=/tmp/install_homebrew.sh
            curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh \
                -o "$HOMEBREW_INSTALL"
            NONINTERACTIVE=1 bash "$HOMEBREW_INSTALL"
            rm -f "$HOMEBREW_INSTALL"
        fi

        # Ensure brew is in PATH for this shell session and future terminals.
        if ! command -v brew &> /dev/null; then
            eval "$(${HOMEBREW_PREFIX}/bin/brew shellenv)"
            HOMEBREW_SHELLENV="eval \"\$(${HOMEBREW_PREFIX}/bin/brew shellenv)\""
            ZPROFILE_PATH=~/.zprofile
            if [ ! -f "$ZPROFILE_PATH" ] || ! grep -qF "$HOMEBREW_SHELLENV" "$ZPROFILE_PATH"; then
                echo "$HOMEBREW_SHELLENV" >> "$ZPROFILE_PATH"
            fi
            echo "Note: run 'source ~/.zprofile' after this script to use brew in future terminals."
        fi
        brew --version

        # Update Homebrew itself first so bottles.rb and other internals are
        # current; stale Homebrew versions can crash on nil bottle metadata.
        brew update

        # HOMEBREW_NO_AUTO_UPDATE prevents further mid-install updates that
        # cause bottle checksum mismatches.
        env HOMEBREW_NO_AUTO_UPDATE=1 brew install python@3.12 git nginx supervisor gnu-sed

        # macOS ships BSD sed; GNU sed is required for `sed -i -e` syntax used
        # throughout this script. Prepend gnu-sed's gnubin so `sed` resolves to gsed.
        export PATH="${HOMEBREW_PREFIX}/opt/gnu-sed/libexec/gnubin:$PATH"

        #brew upgrade openssh nginx supervisor || echo Upgraded packages
        #brew link --overwrite python || echo Linking Python

    # CentOS/RHEL
    elif [ $OS_TYPE == 'CentOS' ]; then
        # Check if EPEL repository is installed by trying to install supervisor
        if dnf list available supervisor --enablerepo=epel &> /dev/null; then
            echo "EPEL is already available - skipping installation."
        else
          sudo dnf install -y epel-release
          if [ $? -eq 0 ]; then
            echo "EPEL repository installed successfully."
          else
            echo "Failed to install EPEL repository."
            exit 1
          fi
        fi
        sudo yum -y update

        echo Installing required packages
        sudo yum install -y wget git nginx gcc supervisor \
            zlib-devel openssl-devel readline-devel libffi-devel \
            sqlite libsqlite3x-devel

            #sqlite-devel \
            #python3 python3-devel python3-pip

        if ! command -v sqlite3 &> /dev/null
        then
            echo "SQLite3 is not installed. Installing ..."
            sudo yum install -y sqlite sqlite-devel
        fi

        # OpenRVDAS requires Python 3.11+. RHEL 9's python3 is 3.9, so
        # install AppStream's python3.11 alongside it; from RHEL 10 on,
        # python3 is new enough. find_python picks whichever is suitable.
        if [ "$OS_VERSION" == '9' ]; then
            sudo yum install -y python3.11 python3.11-devel
        else
            sudo yum install -y python3 python3-devel
        fi

    # Ubuntu/Debian
    elif [ $OS_TYPE == 'Ubuntu' ]; then
        # Repair any interrupted dpkg state before running apt, otherwise apt
        # will refuse to proceed with an error.
        sudo DEBIAN_FRONTEND=noninteractive dpkg --configure -a
        sudo apt-get update
        # DEBIAN_FRONTEND=noninteractive suppresses interactive configuration
        # dialogs (e.g. openssh-server) that cannot be answered when stdin is
        # a pipe (curl | bash) or a non-interactive session.
        # build-essential (the C compiler) is listed explicitly: uwsgi for the
        # Django console has to be compiled, and the compiler otherwise arrives
        # only as a recommended package of python3-pip - which apt skips if
        # python3-pip is already installed (#744). RHEL lists gcc likewise.
        sudo DEBIAN_FRONTEND=noninteractive apt install -y git nginx libreadline-dev \
            python3-dev python3-pip python3-venv libsqlite3-dev \
            openssh-server supervisor libssl-dev build-essential

        # OpenRVDAS requires Python 3.11+. Ubuntu 22.04's python3 is 3.10,
        # so install python3.11 from the deadsnakes PPA alongside it. The
        # PPA is Ubuntu-only; elsewhere, find_python reports the problem.
        if { [[ "$OS_DISTRO" == ubuntu* ]] || [ "$OS_DISTRO" == 'linuxmint' ]; } && \
           ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
            echo "System python3 is $(python3 --version 2>&1); installing python3.11 from ppa:deadsnakes/ppa"
            sudo DEBIAN_FRONTEND=noninteractive apt install -y software-properties-common
            sudo add-apt-repository -y ppa:deadsnakes/ppa
            sudo apt-get update
            sudo DEBIAN_FRONTEND=noninteractive apt install -y \
                python3.11 python3.11-venv python3.11-dev
        fi
    fi
}

###########################################################################
###########################################################################
# Set PYTHON_BIN to the interpreter both virtual environments (the main one
# and the React UI's backend) are built with. OpenRVDAS requires Python
# 3.11+ (requires-python in pyproject.toml); install_prereqs makes sure
# one is installed.
function find_python {
    # On macOS we install python@3.12 explicitly (uWSGI doesn't support 3.14+).
    # python@3.12 is keg-only in Homebrew so it is not in PATH; use the opt path.
    # Derive the Homebrew prefix inline in case install_prereqs hasn't set it.
    if [ "${OS_TYPE:-}" == 'MacOS' ]; then
        local brew_prefix="${HOMEBREW_PREFIX:-$( [ "$(uname -m)" = "arm64" ] && echo /opt/homebrew || echo /usr/local )}"
        PYTHON_BIN="${brew_prefix}/opt/python@3.12/bin/python3.12"
        if [ ! -x "$PYTHON_BIN" ]; then
            echo "ERROR: python@3.12 not found at $PYTHON_BIN. Please run: brew install python@3.12"
            exit_gracefully
        fi
        return
    fi

    # Prefer the system python3 if it's new enough, then the python3.11
    # install_prereqs adds (deadsnakes on Ubuntu 22.04, AppStream on RHEL 9).
    local candidate
    for candidate in python3 python3.11 python3.12; do
        if command -v "$candidate" > /dev/null && \
           "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2> /dev/null; then
            PYTHON_BIN=$(command -v "$candidate")
            return
        fi
    done
    echo "ERROR: OpenRVDAS requires Python 3.11 or newer, but found none;"
    echo "python3 is $(python3 --version 2>&1)."
    exit_gracefully
}

###########################################################################
###########################################################################
# Install OpenRVDAS
function install_openrvdas {
    # Expect the following shell variables to be appropriately set:
    # INSTALL_ROOT - path where openrvdas/ is
    # RVDAS_USER - valid userid
    # OPENRVDAS_REPO - path to OpenRVDAS repo
    # OPENRVDAS_BRANCH - branch of rep to install

    if [ ! -d $INSTALL_ROOT ]; then
      echo "Making install directory \"$INSTALL_ROOT\""
      sudo mkdir -p $INSTALL_ROOT
      sudo chown ${RVDAS_USER} $INSTALL_ROOT
    fi

    cd $INSTALL_ROOT
    if [ ! -e openrvdas ]; then
      echo "Making openrvdas directory."
      sudo mkdir openrvdas
      # Give the directory to the invoking user for now so the git/cp/sed
      # operations below can run unprivileged; the end of this script hands
      # the whole tree to ${RVDAS_USER}.
      sudo chown $(id -un) openrvdas
    fi

    git_trust_openrvdas_dirs "${INSTALL_ROOT}/openrvdas"

    if [ -e openrvdas/.git ] ; then   # If we've already got an installation
      cd openrvdas
      # A previous run will have left the tree owned by ${RVDAS_USER}; take
      # ownership so the git/cp/sed operations below can run as the invoking
      # user. The end of this script hands everything back to ${RVDAS_USER}.
      sudo chown -R $(id -un) .
      # Ensure origin points to the requested repo (may differ on re-installs)
      echo "Fetching branch '$OPENRVDAS_BRANCH' from $OPENRVDAS_REPO"
      git remote set-url origin "$OPENRVDAS_REPO"
      git fetch origin "$OPENRVDAS_BRANCH"
      # Try local branch first; if not found, try tracking the remote branch
      if ! git checkout "$OPENRVDAS_BRANCH" 2>/dev/null && \
         ! git checkout -b "$OPENRVDAS_BRANCH" "origin/$OPENRVDAS_BRANCH" 2>/dev/null ; then
        if git rev-parse --verify --quiet "refs/remotes/origin/$OPENRVDAS_BRANCH" >/dev/null ; then
          # The branch is there, so the checkout itself failed: most often,
          # local changes it would overwrite. Show git's own reason.
          echo "ERROR: Couldn't switch $INSTALL_ROOT/openrvdas to branch '$OPENRVDAS_BRANCH':"
          git checkout "$OPENRVDAS_BRANCH" 2>&1 | sed 's/^/  /'
          echo "Fix that in $INSTALL_ROOT/openrvdas, then run the installer again."
        else
          echo "ERROR: Branch '$OPENRVDAS_BRANCH' not found in $OPENRVDAS_REPO"
        fi
        exit_gracefully
      fi
      git pull
      git submodule update --init
    else                              # If we don't already have an installation
      sudo rm -rf openrvdas           # in case there's a non-git dir there
      sudo mkdir openrvdas
      # Owned by the invoking user so 'git clone' (run unprivileged, below)
      # can write into it; the end of this script hands the whole tree to
      # ${RVDAS_USER}.
      sudo chown $(id -un) openrvdas
      if ! git clone -b "$OPENRVDAS_BRANCH" "$OPENRVDAS_REPO" ; then
        echo "ERROR: Failed to clone branch '$OPENRVDAS_BRANCH' from $OPENRVDAS_REPO"
        exit_gracefully
      fi
      cd openrvdas
      git submodule update --init
    fi

    # Copy widget settings into place and customize for this machine
    cp display/js/widgets/settings.js.dist \
       display/js/widgets/settings.js
    sed -i -e "s/= 'ws'/= '${WEBSOCKET_PROTOCOL}'/g" display/js/widgets/settings.js
    sed -i -e "s/localhost/${HOSTNAME}/g" display/js/widgets/settings.js
    sed -i -e "s/ = 80/ = ${SERVER_PORT}/g" display/js/widgets/settings.js

    # Generate database/settings.py from its template. Site-specific
    # settings go in database/settings_local.py, which it reads (#816).
    cp database/settings.py.dist database/settings.py.new
    sed -i -e "s/DEFAULT_DATABASE_USER = 'rvdas'/DEFAULT_DATABASE_USER = '${RVDAS_USER}'/g" \
           -e "s/DEFAULT_DATABASE_PASSWORD = 'rvdas'/DEFAULT_DATABASE_PASSWORD = '${RVDAS_DATABASE_PASSWORD}'/g" \
        database/settings.py.new
    # 640: it holds the database password, and only the service account
    # (its owner, after the chown at the end of this script) needs to read it
    install_generated_file database/settings.py.new \
        "${INSTALL_ROOT}/openrvdas/database/settings.py" \
        "${INSTALL_ROOT}/openrvdas/database/settings_local.py" 640
}

###########################################################################
###########################################################################
# Set up Python packages
function setup_python_packages {
    # Expect the following shell variables to be appropriately set:
    # INSTALL_ROOT - path where openrvdas/ is

    # Set up virtual environment
    VENV_PATH=$INSTALL_ROOT/openrvdas/venv

    echo "Creating virtual environment"
    cd $INSTALL_ROOT/openrvdas
    find_python

    # If an existing venv was built with a different Python (or is broken),
    # recreate it. Otherwise keep it, so that re-running the installer for
    # one web console doesn't remove the packages the other one needs
    # (uwsgi for Django, FastAPI's for React), and utils/switch_ui.sh can
    # switch between them. Compare the version and the base installation:
    # sys.executable inside a venv is the venv's own python, so the check
    # this replaces never matched, and every run rebuilt the venv (#750).
    if [ -d "$VENV_PATH" ]; then
        VENV_PYTHON="$VENV_PATH/bin/python3"
        PYTHON_ID='import sys; print(sys.version_info[:2], sys.base_prefix)'
        if [ ! -x "$VENV_PYTHON" ] || \
           [ "$("$VENV_PYTHON" -c "$PYTHON_ID" 2>&1)" != "$("$PYTHON_BIN" -c "$PYTHON_ID" 2>&1)" ]; then
            echo "Existing venv uses a different Python; recreating..."
            rm -rf "$VENV_PATH"
        fi
    fi

    $PYTHON_BIN -m venv "$VENV_PATH"
    source $VENV_PATH/bin/activate  # activate virtual environment

    echo "Installing Python packages - please enter sudo password if prompted."
    # For some reason, locked down RHEL8 boxes require sudo here, and require
    # us to execute pip via python. Lord love a duck...
    # shellcheck disable=SC2046  # the cert args are meant to word-split
    if ! venv/bin/python venv/bin/pip3 install $(pip_bootstrap_cert_args) --upgrade pip; then
        pip_failure_hint
        exit_gracefully
    fi
    venv/bin/python venv/bin/pip3 install wheel

    # On macOS ARM, uWSGI's build system can pick up a stale x86_64 OpenSSL
    # from /usr/local. Point it at Homebrew's arm64 OpenSSL explicitly.
    if [ "${OS_TYPE:-}" == 'MacOS' ]; then
        OPENSSL_PREFIX="${HOMEBREW_PREFIX}/opt/openssl@3"
        export LDFLAGS="-L${OPENSSL_PREFIX}/lib ${LDFLAGS:-}"
        export CPPFLAGS="-I${OPENSSL_PREFIX}/include ${CPPFLAGS:-}"
        export PKG_CONFIG_PATH="${OPENSSL_PREFIX}/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
    fi

    # Dependencies are declared in pyproject.toml; installing the project
    # itself pulls them in. This also registers the package so that direct
    # script invocation works without sys.path hacks.
    if [ -f pyproject.toml ]; then
        venv/bin/python venv/bin/pip3 install -e .

        # uwsgi is an optional extra: it's the only web-stack dependency that
        # needs a C compiler, so logger-only (UI_TYPE=none) and React installs
        # don't build it. Django itself is a core dependency, because
        # LoggerManager uses the Django ORM regardless of UI choice.
        # This condition matches the one guarding setup_uwsgi below.
        if [[ "${UI_TYPE:-}" == "django" ]]; then
            echo "Installing uwsgi for the Django web console."
            # uwsgi is built from source. If that fails, say why and stop here,
            # rather than leave pip's long traceback as the last thing shown.
            if ! venv/bin/python venv/bin/pip3 install -e '.[web]'; then
                echo
                echo "ERROR: Building uwsgi for the Django web console failed (see above)."
                echo "uwsgi is compiled during the install, so it needs a C compiler and"
                echo "the Python development headers. Install them and re-run this script:"
                if [ "${OS_TYPE:-}" == 'CentOS' ]; then
                    echo "    sudo dnf install gcc python3-devel    # python3.11-devel on RHEL 9"
                elif [ "${OS_TYPE:-}" == 'Ubuntu' ]; then
                    echo "    sudo apt install build-essential python3-dev"
                else
                    echo "    xcode-select --install"
                fi
                echo "Or choose the React console (UI_TYPE=react), which doesn't need uwsgi."
                exit_gracefully
            fi
        fi
    else
        # Pre-v2.x checkout with no pyproject.toml: fall back to the
        # requirements file, which in those versions still listed packages.
        venv/bin/python venv/bin/pip3 install -r utils/requirements.txt
    fi
}

###########################################################################
###########################################################################
# Set up NGINX
function setup_nginx {

    # CentOS/RHEL or Debian/Ubuntu
    if [ $OS_TYPE == 'CentOS' ] || [ $OS_TYPE == 'Ubuntu' ]; then
        # Disable because we're going to run it via supervisor
        sudo systemctl stop nginx
        sudo systemctl disable nginx # NGINX seems to be enabled by default?
        # The distribution's default site is left alone: supervisord runs
        # nginx with only our generated config (-c), which doesn't include
        # sites-enabled/, so the default site can't conflict with it (#791).
    fi

    if [ "$USE_SSL" == "yes" ]; then
        SERVER_PROTOCOL='ssl'
        SSL_COMMENT=''   # don't comment out SSL stuff
    else
        SERVER_PROTOCOL='default_server'
        SSL_COMMENT='#'   # do comment out SSL stuff
    fi

    # Where nginx's mime.types lives; both UIs' configs include it
    if [ $OS_TYPE == 'MacOS' ]; then
        NGINX_ETC_HOME=${HOMEBREW_PREFIX}/etc
    else
        NGINX_ETC_HOME=/etc
    fi

    # Write the nginx config for BOTH UIs, not just the one selected on this
    # run. Only the selected UI's config is actually loaded (supervisor
    # decides that), but generating both keeps their port/SSL settings in
    # sync. Otherwise the unselected UI's config stays frozen at whatever
    # answers were given the last time that UI was installed, and switching
    # to it later - e.g. via utils/switch_ui.sh - silently serves on a
    # different port, or without SSL, than the UI it replaced.
    # Site-specific nginx settings (access rules, extra locations, TLS
    # tweaks) go in .conf files here, which both UIs' configs include in
    # their main server block. This script never writes them (#791).
    NGINX_LOCAL_DIR=${INSTALL_ROOT}/openrvdas/nginx_local
    mkdir -p "$NGINX_LOCAL_DIR"

    setup_nginx_django
    if [ -d "${INSTALL_ROOT}/openrvdas/web_frontend" ]; then
        setup_nginx_react
    fi
}

###########################################################################
###########################################################################
# Write the nginx config for the Django UI
function setup_nginx_django {
    # Now create the nginx conf file in place and link it up
    cat > $INSTALL_ROOT/openrvdas/django_gui/openrvdas_nginx.conf.new<<EOF
# openrvdas_nginx.conf

worker_processes  auto;
events {
    worker_connections  1024;
}

http {
    include       ${NGINX_ETC_HOME}/nginx/mime.types;
    default_type  application/octet-stream;

    #log_format  main  '$remote_addr - $remote_user [$time_local] "$request" '
    #                  '$status $body_bytes_sent "$http_referer" '
    #                  '"$http_user_agent" "$http_x_forwarded_for"';

    #access_log  logs/access.log  main;

    sendfile        on;
    #tcp_nopush     on;
    keepalive_timeout  65;

    # Map WebSocket upgrade requests so keep-alive connections are not broken
    # when a client does not send an Upgrade header.
    map \$http_upgrade \$connection_upgrade {
        default upgrade;
        ''      close;
    }

    # the upstream component nginx needs to connect to
    upstream django {
        server unix://${INSTALL_ROOT}/openrvdas/django_gui/openrvdas.sock; # for a file socket
    }

    # OpenRVDAS HTTPS server
    server {
        # the port your site will be served on; typically 443
        listen      *:${SERVER_PORT} ${SERVER_PROTOCOL};
        server_name _; # accept any host name
        charset     utf-8;

        # Site-specific settings, which reruns of the installer leave alone
        include     ${NGINX_LOCAL_DIR}/*.conf;

        # Section will be commented out if we're not using SSL
        ${SSL_COMMENT}ssl_certificate     $SSL_CRT_LOCATION;
        ${SSL_COMMENT}ssl_certificate_key $SSL_KEY_LOCATION;
        ${SSL_COMMENT}ssl_protocols       TLSv1.2 TLSv1.3;
        ${SSL_COMMENT}ssl_ciphers         ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA256;
        ${SSL_COMMENT}ssl_prefer_server_ciphers on;
        ${SSL_COMMENT}ssl_session_cache   shared:SSL:10m;
        ${SSL_COMMENT}ssl_session_timeout 1d;
        ${SSL_COMMENT}add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

        # max upload size
        client_max_body_size 75M;   # adjust to taste

        # Django media
        location /media  {
            alias ${INSTALL_ROOT}/openrvdas/media;  # project media files
        }

        location /display {
            alias ${INSTALL_ROOT}/openrvdas/display/html; # display pages
            autoindex on;
        }
        location /js {
            alias ${INSTALL_ROOT}/openrvdas/display/js; # display pages
            default_type application/javascript;
        }
        location /css {
            alias ${INSTALL_ROOT}/openrvdas/display/css; # display pages
            default_type text/css;
        }
        location /static {
            alias ${INSTALL_ROOT}/openrvdas/django_gui/static; # project static files
            autoindex on;
        }
        location /docs {
            alias ${INSTALL_ROOT}/openrvdas/docs; # project doc files
            autoindex on;
        }

        # Internally, Cached Data Server operates on port ${CACHED_DATA_SERVER_PORT};
        # we proxy it externally, serving cached data at $SERVER_PORT/cds-ws
        location /cds-ws {
            proxy_pass http://localhost:${CACHED_DATA_SERVER_PORT};
            proxy_http_version 1.1;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection \$connection_upgrade;
            proxy_set_header Host \$host;
            # Clients coming in this way can read the cache but not publish
            # to it; loggers publish to the CachedDataServer port directly.
            proxy_set_header X-OpenRVDAS-Proxied 1;
        }

        # Finally, send all non-CDS, non-media requests to the Django server.
        location / {
            uwsgi_pass  django;
            include     ${INSTALL_ROOT}/openrvdas/django_gui/uwsgi_params;
        }
    }

$(if [ "$USE_SSL" == "yes" ]; then cat <<REDIRECT
    # Redirect HTTP to HTTPS when SSL is enabled
    server {
        listen      *:${NONSSL_SERVER_PORT} default_server;
        server_name _;
        return 301 https://\$host\$request_uri;
    }
REDIRECT
fi)
}
EOF
    install_generated_file "$INSTALL_ROOT/openrvdas/django_gui/openrvdas_nginx.conf.new" \
        "$INSTALL_ROOT/openrvdas/django_gui/openrvdas_nginx.conf" \
        "${NGINX_LOCAL_DIR}/*.conf"

}

###########################################################################
###########################################################################
# Write the nginx config for the React/FastAPI UI
function setup_nginx_react {
    REACT_NGINX_CONF=$INSTALL_ROOT/openrvdas/web_frontend/openrvdas_nginx.conf

    cat > $REACT_NGINX_CONF.new<<EOF
# openrvdas_nginx.conf - React/FastAPI UI

worker_processes  auto;
events {
    worker_connections  1024;
}

http {
    include       ${NGINX_ETC_HOME}/nginx/mime.types;
    default_type  application/octet-stream;

    sendfile        on;
    keepalive_timeout  65;

    map \$http_upgrade \$connection_upgrade {
        default upgrade;
        ''      close;
    }

    server {
        listen      *:${SERVER_PORT} ${SERVER_PROTOCOL};
        server_name _;
        charset     utf-8;

        # Site-specific settings, which reruns of the installer leave alone
        include     ${NGINX_LOCAL_DIR}/*.conf;

        ${SSL_COMMENT}ssl_certificate     $SSL_CRT_LOCATION;
        ${SSL_COMMENT}ssl_certificate_key $SSL_KEY_LOCATION;
        ${SSL_COMMENT}ssl_protocols       TLSv1.2 TLSv1.3;
        ${SSL_COMMENT}ssl_ciphers         ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA256;
        ${SSL_COMMENT}ssl_prefer_server_ciphers on;
        ${SSL_COMMENT}ssl_session_cache   shared:SSL:10m;
        ${SSL_COMMENT}ssl_session_timeout 1d;
        ${SSL_COMMENT}add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

        client_max_body_size 75M;

        root ${INSTALL_ROOT}/openrvdas/web_frontend/dist;
        index index.html;

        # Static assets - long cache
        location /assets/ {
            expires 1y;
            add_header Cache-Control "public, immutable";
        }

        # Proxy FastAPI (including WebSocket upgrades)
        location /api/v1/ {
            proxy_pass http://127.0.0.1:8000;
            proxy_http_version 1.1;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection \$connection_upgrade;
            proxy_set_header Host \$host;
            proxy_set_header X-Real-IP \$remote_addr;
            proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto \$scheme;
        }

        # CachedDataServer WebSocket proxy
        location /cds-ws {
            proxy_pass http://localhost:${CACHED_DATA_SERVER_PORT};
            proxy_http_version 1.1;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection \$connection_upgrade;
            proxy_set_header Host \$host;
            # Clients coming in this way can read the cache but not publish
            # to it; loggers publish to the CachedDataServer port directly.
            proxy_set_header X-OpenRVDAS-Proxied 1;
        }

$(if [ "$EXPOSE_API_DOCS" == "yes" ]; then cat <<APIDOCS
        # FastAPI OpenAPI docs (optional - disabled by default)
        location ~ ^/(docs|redoc|openapi.json)(/.*)?$ {
            proxy_pass http://127.0.0.1:8000;
            proxy_http_version 1.1;
            proxy_set_header Host \$host;
            proxy_set_header X-Real-IP \$remote_addr;
            proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto \$scheme;
        }
APIDOCS
fi)
        # SPA fallback - all other requests serve index.html
        location / {
            try_files \$uri \$uri/ /index.html;
        }
    }

$(if [ "$USE_SSL" == "yes" ]; then cat <<REDIRECT
    # Redirect HTTP to HTTPS when SSL is enabled
    server {
        listen      *:${NONSSL_SERVER_PORT} default_server;
        server_name _;
        return 301 https://\$host\$request_uri;
    }
REDIRECT
fi)
}
EOF
    install_generated_file "$REACT_NGINX_CONF.new" "$REACT_NGINX_CONF" \
        "${NGINX_LOCAL_DIR}/*.conf"

}

###########################################################################
###########################################################################
# Install Node.js >= MIN_NODE_VERSION if not already present or too old.
# vite 8 needs ^20.19.0 || >=22.12.0, vitest 5 needs ^22.12.0 || ^24 || >=26
# and jsdom needs ^20.19.0 || ^22.13.0 || >=24, so 22.13.0 is the lowest
# version that satisfies both the build and the test toolchain.
MIN_NODE_VERSION=22.13.0

# Succeed if the installed 'node' is at least MIN_NODE_VERSION. Compares
# major.minor.patch numerically (no 'sort -V', which BSD sort lacks).
function node_version_ok {
    command -v node &>/dev/null || return 1
    local have_major have_minor have_patch
    local need_major need_minor need_patch
    IFS=. read -r have_major have_minor have_patch <<< "$(node --version | sed 's/^v//; s/[^0-9.].*//')"
    IFS=. read -r need_major need_minor need_patch <<< "$MIN_NODE_VERSION"
    have_major=${have_major:-0}; have_minor=${have_minor:-0}; have_patch=${have_patch:-0}

    [ "$have_major" -ne "$need_major" ] && { [ "$have_major" -gt "$need_major" ]; return; }
    [ "$have_minor" -ne "$need_minor" ] && { [ "$have_minor" -gt "$need_minor" ]; return; }
    [ "$have_patch" -ge "$need_patch" ]
}

function install_nodejs {
    if node_version_ok; then
        echo "Node.js already installed: $(node --version)"
        return
    elif command -v node &>/dev/null; then
        echo "Node.js $(node --version) is too old (need >= v${MIN_NODE_VERSION}), upgrading..."
    else
        echo "Node.js not found, installing..."
    fi

    if [ $OS_TYPE == 'MacOS' ]; then
        # 'brew install' is a no-op when the formula is already installed,
        # so an outdated brew node has to be upgraded instead.
        if brew list --formula node &>/dev/null; then
            env HOMEBREW_NO_AUTO_UPDATE=1 brew upgrade node
        else
            env HOMEBREW_NO_AUTO_UPDATE=1 brew install node
        fi
    elif [ $OS_TYPE == 'Ubuntu' ]; then
        curl -fsSL https://deb.nodesource.com/setup_lts.x | sudo -E bash -
        sudo DEBIAN_FRONTEND=noninteractive apt install -y nodejs
    elif [ $OS_TYPE == 'CentOS' ]; then
        curl -fsSL https://rpm.nodesource.com/setup_lts.x | sudo bash -
        sudo yum install -y nodejs
    fi

    # Make sure the node now first on PATH is the new one - an older copy
    # (nvm, /usr/local/bin, a versioned brew keg) can still shadow it.
    hash -r
    if ! node_version_ok; then
        echo
        echo "Node.js >= v${MIN_NODE_VERSION} is required to build the React UI,"
        if command -v node &>/dev/null; then
            echo "but '$(command -v node)' is still $(node --version) after installing."
            echo "Remove or reorder the older Node.js on your PATH and re-run the installer."
        else
            echo "but no 'node' was found on PATH after installing."
        fi
        exit_gracefully
    fi
    echo "Node.js installed: $(node --version)"
}

###########################################################################
###########################################################################
# Set up FastAPI web backend
function setup_new_ui_backend {
    BACKEND_DIR=${INSTALL_ROOT}/openrvdas/web_backend
    BACKEND_VENV=${BACKEND_DIR}/.venv

    # The URL users reach the web console at; the backend builds
    # password-reset links from it. Leave out the port only when it's the
    # scheme's default.
    if [ "$USE_SSL" == "yes" ]; then
        FRONTEND_URL="https://${HOSTNAME}"
        _DEFAULT_PORT=443
    else
        FRONTEND_URL="http://${HOSTNAME}"
        _DEFAULT_PORT=80
    fi
    if [ "$SERVER_PORT" != "$_DEFAULT_PORT" ]; then
        FRONTEND_URL="${FRONTEND_URL}:${SERVER_PORT}"
    fi

    # Create .env only if it doesn't already exist
    if [ ! -f "${BACKEND_DIR}/.env" ]; then
        echo "Creating web backend .env..."
        SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")

        # No DEFAULT_ADMIN_* here: the admin account is created with the
        # backend's command-line tool below, so its password never touches
        # the disk.
        cat > "${BACKEND_DIR}/.env" <<EOF
DATABASE_URL=sqlite+aiosqlite:////${BACKEND_DIR}/db.sqlite3
SECRET_KEY=${SECRET_KEY}
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7
FRONTEND_URL=${FRONTEND_URL}
CACHED_DATA_SERVER_HOST=localhost
CACHED_DATA_SERVER_PORT=${CACHED_DATA_SERVER_PORT}
ENVIRONMENT=Production
EOF
        echo "Web backend .env created."
    else
        echo "Web backend .env already exists; updating FRONTEND_URL and merging new keys..."
        sed -i -e "s|^FRONTEND_URL=.*|FRONTEND_URL=${FRONTEND_URL}|" "${BACKEND_DIR}/.env"

        # Merge any keys added to the template since first install, skipping
        # SECRET_KEY (must not rotate).
        _BACKEND_DEFAULTS=$(cat <<ENVDEFAULTS
DATABASE_URL=sqlite+aiosqlite:////${BACKEND_DIR}/db.sqlite3
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7
FRONTEND_URL=${FRONTEND_URL}
CACHED_DATA_SERVER_HOST=localhost
CACHED_DATA_SERVER_PORT=${CACHED_DATA_SERVER_PORT}
ENVIRONMENT=Production
ENVDEFAULTS
)
        while IFS= read -r line; do
            [[ "$line" =~ ^[[:space:]]*$ || "$line" =~ ^# ]] && continue
            key="${line%%=*}"
            if ! grep -q "^${key}=" "${BACKEND_DIR}/.env"; then
                echo "$line" >> "${BACKEND_DIR}/.env"
                echo "  Added missing key: ${key}"
            fi
        done <<< "$_BACKEND_DEFAULTS"
    fi

    # Settings that follow this run's answers, so they replace whatever an
    # earlier run wrote rather than being merged only when missing.
    #   EXPOSE_API_DOCS: the backend serves /docs, /redoc and /openapi.json
    #     only when this is true (nginx proxies them only then, too).
    #   COOKIE_SECURE: browsers drop Secure cookies on plain-HTTP pages, and
    #     the React UI restores the login session from the refresh cookie, so
    #     without SSL it must be false or every reload logs the user out.
    #   ALLOW_SELF_REGISTER: always false. OpenRVDAS has one web account, the
    #     admin created here (#768); an earlier "true" is overwritten.
    if [ "$EXPOSE_API_DOCS" == "yes" ]; then _API_DOCS=true; else _API_DOCS=false; fi
    if [ "$USE_SSL" == "yes" ]; then _COOKIE_SECURE=true; else _COOKIE_SECURE=false; fi
    for setting in "EXPOSE_API_DOCS=${_API_DOCS}" "COOKIE_SECURE=${_COOKIE_SECURE}" \
                   "ALLOW_SELF_REGISTER=false"; do
        key="${setting%%=*}"
        if grep -q "^${key}=" "${BACKEND_DIR}/.env"; then
            sed -i -e "s|^${key}=.*|${setting}|" "${BACKEND_DIR}/.env"
        else
            echo "$setting" >> "${BACKEND_DIR}/.env"
        fi
    done

    echo "Creating web backend virtual environment..."
    # Use the same interpreter as the main venv. find_python guarantees
    # 3.11+, which web_backend/pyproject.toml also requires (its app/main.py
    # uses the stdlib tomllib, new in 3.11).
    find_python
    BACKEND_PYTHON="$PYTHON_BIN"

    # Remove a pre-existing venv that was built with a different Python;
    # trying to update it in-place produces "No such file or directory:
    # .../python3.12" (or whichever interpreter it was originally built
    # with). Compare reported versions rather than a hardcoded "3.12"
    # string, since BACKEND_PYTHON differs by platform.
    if [ -d "$BACKEND_VENV" ]; then
        VENV_PYTHON="$BACKEND_VENV/bin/python3"
        if [ ! -x "$VENV_PYTHON" ] || [ "$("$VENV_PYTHON" --version 2>&1)" != "$("$BACKEND_PYTHON" --version 2>&1)" ]; then
            echo "Existing backend venv uses a different Python; recreating..."
            rm -rf "$BACKEND_VENV"
        fi
    fi

    "$BACKEND_PYTHON" -m venv "$BACKEND_VENV"
    # shellcheck disable=SC2046  # the cert args are meant to word-split
    if ! "$BACKEND_VENV/bin/pip" install $(pip_bootstrap_cert_args) --upgrade pip --quiet; then
        pip_failure_hint
        exit_gracefully
    fi
    "$BACKEND_VENV/bin/pip" install -r "$BACKEND_DIR/requirements.txt"

    # GET /api/v1/version reports the OpenRVDAS version via
    # logger/utils/read_version.py, which the backend imports through
    # sys.path. get_version() asks setuptools_scm to read the version live
    # from the git tree, so setuptools_scm must be in this venv. OpenRVDAS
    # itself is deliberately NOT pip-installed here: its metadata would only
    # be a stale fallback, and installing it with --no-deps makes pip print
    # a spurious "dependency conflicts" ERROR for Django etc., which live in
    # the main venv. Keep this range in sync with setuptools_scm in the
    # top-level pyproject.toml.
    "$BACKEND_VENV/bin/pip" install --quiet "setuptools_scm>=8,<11"

    # Install packages needed by async_fastapi_server_api into the main venv
    # so logger_manager can import them when using --database fastapi. Take
    # their version ranges from the backend's requirements.txt, so both venvs
    # run the versions the backend was tested with (and an older copy already
    # in the main venv is upgraded). pydantic comes with fastapi.
    echo "Installing FastAPI dependencies into main OpenRVDAS venv..."
    MAIN_VENV_FASTAPI_REQS=$(grep -E '^(fastapi|sqlalchemy|aiosqlite|greenlet|pydantic-settings)[<>=]' \
        "$BACKEND_DIR/requirements.txt" || true)
    if [ "$(echo "$MAIN_VENV_FASTAPI_REQS" | grep -c .)" -ne 5 ]; then
        echo "Couldn't find fastapi, sqlalchemy, aiosqlite, greenlet and"
        echo "pydantic-settings in $BACKEND_DIR/requirements.txt; found:"
        echo "$MAIN_VENV_FASTAPI_REQS"
        exit 1
    fi
    # Unquoted on purpose: one argument per line. No line contains spaces
    # or glob characters.
    "${INSTALL_ROOT}/openrvdas/venv/bin/pip" install --quiet \
        $MAIN_VENV_FASTAPI_REQS

    # Installers before #768 wrote the admin password into .env and removed
    # it after the migration; one that failed in between left it there.
    sed -i -e '/^DEFAULT_ADMIN_USERNAME=/d' \
           -e '/^DEFAULT_ADMIN_PASSWORD=/d' \
           -e '/^DEFAULT_ADMIN_FULLNAME=/d' \
           -e '/^DEFAULT_ADMIN_EMAIL=/d' \
           "${BACKEND_DIR}/.env"

    echo "Running database migrations..."
    cd "$BACKEND_DIR"
    "$BACKEND_VENV/bin/alembic" upgrade head
    cd ${INSTALL_ROOT}/openrvdas

    # WEB_ADMIN_PASS is set on a new install, or on a re-run when the
    # password is to be reset. The tool reads it from stdin (printf is a
    # shell builtin, so it never appears in a process listing).
    if [ -n "$WEB_ADMIN_PASS" ]; then
        # One username per line, or "No users".
        _WEB_USERS=$(backend_users list | cut -f1)
        if [ -z "$_WEB_USERS" ]; then
            echo "Couldn't list the web UI's accounts (see above)."
            exit 1
        elif echo "$_WEB_USERS" | grep -Fxq "$WEB_ADMIN_USER"; then
            echo "Setting the password of web UI admin '${WEB_ADMIN_USER}'..."
            if ! printf '%s\n' "$WEB_ADMIN_PASS" | backend_users reset-password \
                    "$WEB_ADMIN_USER" --password-stdin; then
                echo "WARNING: the password was not changed (see above). To reset it later:"
                web_admin_reset_command "$WEB_ADMIN_USER"
            fi
        elif [ "$_WEB_USERS" == "No users" ]; then
            # Without this account nobody can log in, so a failure stops here.
            echo "Creating web UI admin '${WEB_ADMIN_USER}'..."
            if ! printf '%s\n' "$WEB_ADMIN_PASS" | backend_users create \
                    "$WEB_ADMIN_USER" --email admin@example.com \
                    --full-name Administrator --role admin --password-stdin; then
                echo "Couldn't create web UI admin '${WEB_ADMIN_USER}' (see above)."
                exit 1
            fi
        else
            # Never a second account (#768): most likely a mistyped name.
            echo "WARNING: there's no web UI account named '${WEB_ADMIN_USER}', so no"
            echo "password was changed. Existing accounts: $(echo $_WEB_USERS)"
            echo "To reset one of them:"
            web_admin_reset_command "<username>"
        fi
        WEB_ADMIN_PASS=
        unset WEB_ADMIN_PASS
    fi
}

###########################################################################
# Run the backend's account tool (web_backend/app/scripts/users.py) from the
# backend directory, where it finds its .env. Expects BACKEND_DIR and
# BACKEND_VENV. stdin is passed through, for --password-stdin.
function backend_users {
    (cd "$BACKEND_DIR" && "$BACKEND_VENV/bin/python" -m app.scripts.users "$@")
}

###########################################################################
# Print the command that resets the web UI admin's password ($1) after the
# install, when the tree belongs to RVDAS_USER.
function web_admin_reset_command {
    echo "  cd ${INSTALL_ROOT}/openrvdas/web_backend && \\"
    echo "    sudo -u ${RVDAS_USER} .venv/bin/python -m app.scripts.users reset-password $1"
}

###########################################################################
# Ask for a new web UI admin password twice, without echo, until the two
# match and the backend would accept it (app/utils.py password_problem:
# at least 8 characters, at most 72 bytes). Sets WEB_ADMIN_PASS.
function read_web_admin_password {
    while true; do
        IFS= read -r -s -p "  New admin password: " WEB_ADMIN_PASS
        echo
        IFS= read -r -s -p "  Type it again to confirm: " _WEB_ADMIN_PASS2
        echo
        if [ "$WEB_ADMIN_PASS" != "$_WEB_ADMIN_PASS2" ]; then
            echo "  The passwords don't match. Try again."
        elif [ ${#WEB_ADMIN_PASS} -lt 8 ]; then
            echo "  Use at least 8 characters."
        elif [ "$(printf '%s' "$WEB_ADMIN_PASS" | LC_ALL=C wc -c | tr -d ' ')" -gt 72 ]; then
            echo "  Use at most 72 bytes (fewer characters if it has accented"
            echo "  letters or symbols)."
        else
            break
        fi
    done
    _WEB_ADMIN_PASS2=
}

###########################################################################
###########################################################################
# Build the React frontend
function setup_new_ui_frontend {
    FRONTEND_DIR=${INSTALL_ROOT}/openrvdas/web_frontend

    install_nodejs

    # Seed .env from .env.dist if it doesn't exist yet; on reinstall merge
    # any keys present in .env.dist but missing from .env.
    if [ ! -f "${FRONTEND_DIR}/.env" ]; then
        echo "Creating web frontend .env from .env.dist..."
        cp "${FRONTEND_DIR}/.env.dist" "${FRONTEND_DIR}/.env"
    else
        echo "Web frontend .env already exists; merging new keys from .env.dist..."
        while IFS= read -r line; do
            # Skip blank lines and comments
            [[ "$line" =~ ^[[:space:]]*$ || "$line" =~ ^# ]] && continue
            key="${line%%=*}"
            if ! grep -q "^${key}=" "${FRONTEND_DIR}/.env"; then
                echo "$line" >> "${FRONTEND_DIR}/.env"
                echo "  Added missing key: ${key}"
            fi
        done < "${FRONTEND_DIR}/.env.dist"

        # Removed in web_frontend v2.0.0: whether self-registration is
        # offered is now up to the backend (ALLOW_SELF_REGISTER, off).
        sed -i -e '/^# Allow users to self-register/d' \
               -e '/^VITE_ALLOW_SELF_REGISTER=/d' "${FRONTEND_DIR}/.env"
    fi

    echo "Installing frontend dependencies..."
    cd "$FRONTEND_DIR"
    npm ci --silent
    echo "Building frontend..."
    npm run build
    cd ${INSTALL_ROOT}/openrvdas
}

###########################################################################
###########################################################################
# Set up certificate files, if requested
function setup_ssl_certificate {
    echo "Certificate will be placed in ${SSL_CRT_LOCATION}"
    echo "Key will be placed in ${SSL_KEY_LOCATION}"
    echo

    # Build SAN list: always include hostname, localhost and loopback
    local SAN_LIST="DNS:${HOSTNAME},DNS:localhost,IP:127.0.0.1"
    local SERVER_IP
    SERVER_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    if [ -n "$SERVER_IP" ] && [ "$SERVER_IP" != "127.0.0.1" ]; then
        SAN_LIST="${SAN_LIST},IP:${SERVER_IP}"
    fi

    # Use -addext if supported (OpenSSL >= 1.1.1), otherwise fall back to a
    # temporary config file. Both produce a cert with Subject Alternative
    # Names, which modern browsers require.
    if openssl req -help 2>&1 | grep -q '\-addext'; then
        openssl req \
            -newkey rsa:4096 -nodes -keyout "${SSL_KEY_LOCATION}" \
            -x509 -days 3650 -out "${SSL_CRT_LOCATION}" \
            -subj "/CN=${HOSTNAME}/O=OpenRVDAS" \
            -addext "subjectAltName=${SAN_LIST}"
    else
        local OPENSSL_CNF
        OPENSSL_CNF=$(mktemp)
        cat > "$OPENSSL_CNF" <<SSLCNF
[req]
distinguished_name = req_distinguished_name
x509_extensions    = v3_req
prompt             = no

[req_distinguished_name]
CN = ${HOSTNAME}
O  = OpenRVDAS

[v3_req]
subjectAltName = ${SAN_LIST}
SSLCNF
        openssl req \
            -newkey rsa:4096 -nodes -keyout "${SSL_KEY_LOCATION}" \
            -x509 -days 3650 -out "${SSL_CRT_LOCATION}" \
            -config "$OPENSSL_CNF"
        rm -f "$OPENSSL_CNF"
    fi

    chmod 600 "${SSL_KEY_LOCATION}"

    echo
    echo "Self-signed certificate created (valid 10 years, SAN: ${SAN_LIST})."
    echo "Browsers will show a security warning for self-signed certificates."
    echo "See docs/secure_websockets.md for guidance on trusting the certificate."
}

###########################################################################
###########################################################################
# Set up Django
function setup_django {
    # Expect the following shell variables to be appropriately set:
    # RVDAS_USER - valid userid
    # RVDAS_DATABASE_PASSWORD - string to use for Django/database password

    cd ${INSTALL_ROOT}/openrvdas
    source ${INSTALL_ROOT}/openrvdas/venv/bin/activate

    # Django's secret key: one per install, created once and kept, since
    # changing it logs everyone out. settings.py reads it. Until v2.8.0 every
    # install used the key committed in settings.py.dist.
    DJANGO_SECRET_KEY_FILE=${INSTALL_ROOT}/openrvdas/django_gui/secret_key
    if [ ! -s "$DJANGO_SECRET_KEY_FILE" ]; then
        echo "Creating a secret key for Django in $DJANGO_SECRET_KEY_FILE"
        (umask 077; python3 -c "import secrets; print(secrets.token_urlsafe(50))" \
            > "$DJANGO_SECRET_KEY_FILE")
    fi
    chmod 640 "$DJANGO_SECRET_KEY_FILE"

    # Generate django_gui/settings.py from its template. Site-specific
    # settings, e.g. more ALLOWED_HOSTS, go in django_gui/settings_local.py,
    # which it reads (#816).
    cp django_gui/settings.py.dist django_gui/settings.py.new
    sed -i -e "s/WEBSOCKET_PROTOCOL = 'ws'/WEBSOCKET_PROTOCOL = '${WEBSOCKET_PROTOCOL}'/g" \
           -e "s/WEBSOCKET_PORT = 80/WEBSOCKET_PORT = ${SERVER_PORT}/g" \
           -e "s/'USER': 'rvdas'/'USER': '${RVDAS_USER}'/g" \
           -e "s/'PASSWORD': 'rvdas'/'PASSWORD': '${RVDAS_DATABASE_PASSWORD}'/g" \
        django_gui/settings.py.new
    install_generated_file django_gui/settings.py.new \
        "${INSTALL_ROOT}/openrvdas/django_gui/settings.py" \
        "${INSTALL_ROOT}/openrvdas/django_gui/settings_local.py" 640  # holds the database password

    # NOTE: we're still inside virtualenv, so we're getting the python
    # that was installed under it.
    python3 manage.py makemigrations django_gui
    python3 manage.py migrate
    rm -rf static
    python3 manage.py collectstatic --no-input --clear --link -v 0
    chmod -R og+rX static

    # A temporary hack to allow the display/ pages to be accessed by Django
    # in their old location of static/widgets/
    cd static;ln -s html widgets;cd ..

    # Bass-ackwards way of creating superuser $RVDAS_USER, as the
    # createsuperuser command won't work from a script
    python3 manage.py shell <<EOF
from django.contrib.auth.models import User
try:
  User.objects.get(username='${RVDAS_USER}').delete()
except User.DoesNotExist:
  pass

User.objects.create_superuser('${RVDAS_USER}',
                              '${RVDAS_USER}@example.com',
                              '${RVDAS_DATABASE_PASSWORD}')
EOF
}

###########################################################################
###########################################################################
# Set up UWSGI
function setup_uwsgi {
    # Expect the following shell variables to be appropriately set:
    # HOSTNAME - name of host
    # INSTALL_ROOT - path where openrvdas/ is

    # MacOS
    if [ $OS_TYPE == 'MacOS' ]; then
        ETC_HOME=${HOMEBREW_PREFIX}/etc

    # CentOS/RHEL and Ubuntu/Debian
    elif [ $OS_TYPE == 'CentOS' ] || [ $OS_TYPE == 'Ubuntu' ]; then
        ETC_HOME=/etc
    fi
    cp $ETC_HOME/nginx/uwsgi_params $INSTALL_ROOT/openrvdas/django_gui

    cat > ${INSTALL_ROOT}/openrvdas/django_gui/openrvdas_uwsgi.ini <<EOF
# openrvdas_uwsgi.ini file
[uwsgi]

# Django-related settings
# the base directory (full path)
chdir           = ${INSTALL_ROOT}/openrvdas
# Django's wsgi file
module          = django_gui.wsgi
# Where to find bin/python
home            = ${INSTALL_ROOT}/openrvdas/venv

# process-related settings
# master
master          = true
# maximum number of worker processes
processes       = 10
# the socket (use the full path to be safe
socket          = ${INSTALL_ROOT}/openrvdas/django_gui/openrvdas.sock
# ... with appropriate permissions - may be needed
# chmod-socket    = 664
chmod-socket    = 666
# clear environment on exit
vacuum          = true
EOF

    # Make vassal directory and copy symlink in
    [ -e $ETC_HOME/uwsgi/vassals ] || sudo mkdir -p $ETC_HOME/uwsgi/vassals
    sudo ln -sf ${INSTALL_ROOT}/openrvdas/django_gui/openrvdas_uwsgi.ini \
          $ETC_HOME/uwsgi/vassals/

    # If installing under a home directory, nginx (running as www-data) cannot
    # traverse the path to the uwsgi socket unless the home dir has o+x.
    if [[ "$INSTALL_ROOT" == /home/* ]]; then
        HOME_DIR=$(echo "$INSTALL_ROOT" | cut -d'/' -f1-3)
        echo "Adding world-execute permission to $HOME_DIR so nginx can reach the uwsgi socket."
        sudo chmod o+x "$HOME_DIR"
    fi
}

###########################################################################
###########################################################################
# Set up supervisord files
function setup_supervisor {
    # Expect the following shell variables to be appropriately set:
    # RVDAS_USER - valid username
    # INSTALL_ROOT - path where openrvdas/ is found
    # OPENRVDAS_AUTOSTART - 'true' if we're to autostart, else 'false'

    # Comment out UI-specific supervisor entries based on chosen UI type.
    if [[ "$UI_TYPE" == "django" ]]; then
        DJANGO_GUI_COMMENT=''
        REACT_GUI_COMMENT=';'
    elif [[ "$UI_TYPE" == "react" ]]; then
        DJANGO_GUI_COMMENT=';'
        REACT_GUI_COMMENT=''
    else
        DJANGO_GUI_COMMENT=';'
        REACT_GUI_COMMENT=';'
    fi

    if [[ $OS_TYPE == 'MacOS' ]];then
        MAC_COMMENT=';'
    else
        MAC_COMMENT=''
    fi


    VENV_BIN=${INSTALL_ROOT}/openrvdas/venv/bin
    if [ $OPENRVDAS_AUTOSTART = 'yes' ]; then
        AUTOSTART=true
    else
        AUTOSTART=false
    fi

    # Whether the simulation script is commented out, and if not,
    # whether it should autorun on boot
    SIMULATE_NBP_COMMENT=';'
    AUTOSTART_SIMULATE_NBP='false'
    if [ $INSTALL_SIMULATE_NBP = 'yes' ]; then
        SIMULATE_NBP_COMMENT=''
    fi
    if [ $RUN_SIMULATE_NBP = 'yes' ]; then
        AUTOSTART_SIMULATE_NBP='true'
    fi

    # MacOS
    if [ $OS_TYPE == 'MacOS' ]; then
        ETC_HOME=${HOMEBREW_PREFIX}/etc
        HTTP_HOST=127.0.0.1
        NGINX_BIN=${HOMEBREW_PREFIX}/bin/nginx
        SUPERVISOR_DIR=${HOMEBREW_PREFIX}/etc/supervisor.d
        SUPERVISOR_SUFFIX='ini'
        SUPERVISOR_SOCK=${HOMEBREW_PREFIX}/var/run/supervisor.sock
        COMMENT_SOCK_OWNER=';'
        UBUNTU_HTTP_COMMENT=''
        mkdir -p ${SUPERVISOR_DIR}

    # CentOS/RHEL
    elif [ $OS_TYPE == 'CentOS' ]; then
        ETC_HOME=/etc
        HTTP_HOST='*'
        NGINX_BIN=/usr/sbin/nginx
        SUPERVISOR_DIR=/etc/supervisord.d
        SUPERVISOR_SUFFIX='ini'
        SUPERVISOR_SOCK=/var/run/supervisor/supervisor.sock
        COMMENT_SOCK_OWNER=''
        UBUNTU_HTTP_COMMENT=''

    # Ubuntu/Debian
    elif [ $OS_TYPE == 'Ubuntu' ]; then
        ETC_HOME=/etc
        HTTP_HOST='*'
        NGINX_BIN=/usr/sbin/nginx
        SUPERVISOR_DIR=/etc/supervisor/conf.d
        SUPERVISOR_SUFFIX='conf'
        SUPERVISOR_SOCK=/var/run/supervisor.sock
        COMMENT_SOCK_OWNER=''
        # [unix_http_server] must not appear in conf.d on Ubuntu — supervisor's
        # [include] does not merge singleton sections from included files, so
        # that block would be silently ignored or cause a parse error. The main
        # supervisord.conf is patched directly below instead.
        UBUNTU_HTTP_COMMENT='; '
    fi

    # Ubuntu: patch the system supervisord.conf so that socket permissions
    # actually take effect for the rvdas group.
    if [ $OS_TYPE == 'Ubuntu' ]; then
        UBUNTU_SUPERVISOR_CONF=/etc/supervisor/supervisord.conf
        if [ -f "$UBUNTU_SUPERVISOR_CONF" ]; then
            sudo sed -i 's/chmod=0700/chmod=0770/' "$UBUNTU_SUPERVISOR_CONF"
            sudo grep -q 'chown=nobody' "$UBUNTU_SUPERVISOR_CONF" || \
                sudo sed -i "/chmod=0770/a chown=nobody:${RVDAS_GROUP}" "$UBUNTU_SUPERVISOR_CONF"
        fi
    fi

    SUPERVISOR_FILE=$SUPERVISOR_DIR/openrvdas.${SUPERVISOR_SUFFIX}
    LOGGER_MANAGER_FILE=$SUPERVISOR_DIR/openrvdas_logger_manager.${SUPERVISOR_SUFFIX}
    CACHED_DATA_FILE=$SUPERVISOR_DIR/openrvdas_cached_data.${SUPERVISOR_SUFFIX}
    DJANGO_FILE=$SUPERVISOR_DIR/openrvdas_django.${SUPERVISOR_SUFFIX}
    REACT_FILE=$SUPERVISOR_DIR/openrvdas_react.${SUPERVISOR_SUFFIX}
    SIMULATE_FILE=$SUPERVISOR_DIR/openrvdas_simulate.${SUPERVISOR_SUFFIX}

    sudo mkdir -p $SUPERVISOR_DIR

    #######################################################
    # Write out the overall supervisor file, filling in variables
    TEMP_FILE=/tmp/openrvdas_tmp.ini
    sudo rm -f $TEMP_FILE

    cat > $TEMP_FILE <<EOF
; Override the default socket permissions to allow user $RVDAS_USER to run
; supervisorctl without sudo. On Ubuntu this is handled by patching the main
; supervisord.conf directly; on CentOS/MacOS it is set here in conf.d.
${MAC_COMMENT}${UBUNTU_HTTP_COMMENT}[unix_http_server]
${MAC_COMMENT}${UBUNTU_HTTP_COMMENT}file=$SUPERVISOR_SOCK   ; (the path to the socket file)
${MAC_COMMENT}${UBUNTU_HTTP_COMMENT}chmod=0770              ; socket file mode (default 0700)
${MAC_COMMENT}${UBUNTU_HTTP_COMMENT}${COMMENT_SOCK_OWNER}chown=nobody:${RVDAS_GROUP}
EOF

    if [ $SUPERVISORD_WEBINTERFACE == 'yes' ]; then
        cat >> $TEMP_FILE <<EOF

[inet_http_server]
port=*:${SUPERVISORD_WEBINTERFACE_PORT}
EOF
        if [ $SUPERVISORD_WEBINTERFACE_AUTH == 'yes' ]; then
            SUPERVISORD_WEBINTERFACE_HASH=`echo -n ${SUPERVISORD_WEBINTERFACE_PASS} | sha1sum | awk '{printf("{SHA}%s",$1)}'`
            cat >> $TEMP_FILE <<EOF
username=${SUPERVISORD_WEBINTERFACE_USER}
password=${SUPERVISORD_WEBINTERFACE_HASH} ; echo -n "<password>" | sha1sum | awk '{printf("{SHA}%s",\$1)}'
EOF
        fi
    fi
    sudo mv $TEMP_FILE $SUPERVISOR_FILE

    #######################################################
    # Write out the Logger Manager file
    # Use fastapi database backend when React UI is selected so logger_manager
    # shares the same SQLite DB as the FastAPI backend.
    if [[ "$UI_TYPE" == "react" ]]; then
        LOGGER_MANAGER_DATABASE=fastapi
    else
        LOGGER_MANAGER_DATABASE=django
    fi
    LOGGER_MANAGER_SNAPSHOT_ARG=
    if [ "$LOGGER_MANAGER_SNAPSHOTS" == 'yes' ] && [ -n "$LOGGER_MANAGER_SNAPSHOT_DIR" ]; then
        LOGGER_MANAGER_SNAPSHOT_ARG=" --snapshot_dir ${LOGGER_MANAGER_SNAPSHOT_DIR}"
    fi
    cat > $TEMP_FILE <<EOF
; Supervisor configurations for LoggerManager
[program:logger_manager]
command=${VENV_BIN}/python server/logger_manager.py --database ${LOGGER_MANAGER_DATABASE} --data_server_websocket :${CACHED_DATA_SERVER_PORT} -v -V --no-console${LOGGER_MANAGER_SNAPSHOT_ARG}
environment=PYTHONPATH="${INSTALL_ROOT}/openrvdas",PATH="${VENV_BIN}:/usr/bin:/usr/local/bin"
directory=${INSTALL_ROOT}/openrvdas
priority=20
autostart=$AUTOSTART
autorestart=true
startretries=3
killasgroup=true
stderr_logfile=/var/log/openrvdas/logger_manager.stderr
stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
user=$RVDAS_USER
EOF
    sudo mv $TEMP_FILE $LOGGER_MANAGER_FILE

    #######################################################
    # Write out the Cached Data Server file
    cat > $TEMP_FILE <<EOF
; Supervisor configurations for LoggerManager and CachedDataServer
[program:cached_data_server]
command=${VENV_BIN}/python server/cached_data_server.py --port ${CACHED_DATA_SERVER_PORT}${CDS_HOST_ARG} --disk_cache /var/tmp/openrvdas/disk_cache --max_records 8640 -v
environment=PYTHONPATH="${INSTALL_ROOT}/openrvdas",PATH="${VENV_BIN}:/usr/bin:/usr/local/bin"
directory=${INSTALL_ROOT}/openrvdas
priority=10
autostart=$AUTOSTART
autorestart=true
startretries=3
killasgroup=true
stderr_logfile=/var/log/openrvdas/cached_data_server.stderr
stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
user=$RVDAS_USER
EOF
    sudo mv $TEMP_FILE $CACHED_DATA_FILE


    #######################################################
    # Write out the Django GUI supervisor file
    cat > $TEMP_FILE <<EOF
; Supervisor configurations for Django GUI
${DJANGO_GUI_COMMENT}[program:nginx]
${DJANGO_GUI_COMMENT}command=${NGINX_BIN} -g 'daemon off;' -c ${INSTALL_ROOT}/openrvdas/django_gui/openrvdas_nginx.conf
${DJANGO_GUI_COMMENT}directory=${INSTALL_ROOT}/openrvdas
${DJANGO_GUI_COMMENT}priority=30
${DJANGO_GUI_COMMENT}autostart=$AUTOSTART
${DJANGO_GUI_COMMENT}autorestart=true
${DJANGO_GUI_COMMENT}startretries=3
${DJANGO_GUI_COMMENT}killasgroup=true
${DJANGO_GUI_COMMENT}stopasgroup=true
${DJANGO_GUI_COMMENT}stderr_logfile=/var/log/openrvdas/nginx.stderr
${DJANGO_GUI_COMMENT}stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
${DJANGO_GUI_COMMENT}stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
${DJANGO_GUI_COMMENT};user=$RVDAS_USER

${DJANGO_GUI_COMMENT}[program:uwsgi]
${DJANGO_GUI_COMMENT}command=${VENV_BIN}/uwsgi ${INSTALL_ROOT}/openrvdas/django_gui/openrvdas_uwsgi.ini --thunder-lock --enable-threads
${DJANGO_GUI_COMMENT}stopsignal=INT
${DJANGO_GUI_COMMENT}directory=${INSTALL_ROOT}/openrvdas
${DJANGO_GUI_COMMENT}priority=30
${DJANGO_GUI_COMMENT}autostart=$AUTOSTART
${DJANGO_GUI_COMMENT}autorestart=true
${DJANGO_GUI_COMMENT}startretries=3
${DJANGO_GUI_COMMENT}killasgroup=true
${DJANGO_GUI_COMMENT}stderr_logfile=/var/log/openrvdas/uwsgi.stderr
${DJANGO_GUI_COMMENT}stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
${DJANGO_GUI_COMMENT}stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
${DJANGO_GUI_COMMENT}user=$RVDAS_USER

${DJANGO_GUI_COMMENT}[group:django]
${DJANGO_GUI_COMMENT}programs=nginx,uwsgi
EOF
    sudo mv $TEMP_FILE $DJANGO_FILE

    #######################################################
    # Write out the React/FastAPI UI supervisor file
    cat > $TEMP_FILE <<EOF
; Supervisor configurations for React/FastAPI UI
${REACT_GUI_COMMENT}[program:nginx]
${REACT_GUI_COMMENT}command=${NGINX_BIN} -g 'daemon off;' -c ${INSTALL_ROOT}/openrvdas/web_frontend/openrvdas_nginx.conf
${REACT_GUI_COMMENT}directory=${INSTALL_ROOT}/openrvdas
${REACT_GUI_COMMENT}priority=30
${REACT_GUI_COMMENT}autostart=$AUTOSTART
${REACT_GUI_COMMENT}autorestart=true
${REACT_GUI_COMMENT}startretries=3
${REACT_GUI_COMMENT}killasgroup=true
${REACT_GUI_COMMENT}stopasgroup=true
${REACT_GUI_COMMENT}stderr_logfile=/var/log/openrvdas/nginx.stderr
${REACT_GUI_COMMENT}stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
${REACT_GUI_COMMENT}stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
${REACT_GUI_COMMENT};user=$RVDAS_USER

${REACT_GUI_COMMENT}[program:uvicorn]
${REACT_GUI_COMMENT}command=${INSTALL_ROOT}/openrvdas/web_backend/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
${REACT_GUI_COMMENT}directory=${INSTALL_ROOT}/openrvdas/web_backend
${REACT_GUI_COMMENT}priority=30
${REACT_GUI_COMMENT}autostart=$AUTOSTART
${REACT_GUI_COMMENT}autorestart=true
${REACT_GUI_COMMENT}startretries=3
${REACT_GUI_COMMENT}killasgroup=true
${REACT_GUI_COMMENT}stopasgroup=true
${REACT_GUI_COMMENT}stderr_logfile=/var/log/openrvdas/uvicorn.stderr
${REACT_GUI_COMMENT}stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
${REACT_GUI_COMMENT}stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
${REACT_GUI_COMMENT}user=$RVDAS_USER

${REACT_GUI_COMMENT}[group:react_ui]
${REACT_GUI_COMMENT}programs=nginx,uvicorn
EOF
    sudo mv $TEMP_FILE $REACT_FILE

    #######################################################
    # Write out the simulator commands, filling in variables
    cat > $TEMP_FILE <<EOF
; Supervisor configurations for OpenRVDAS data simulator
${SIMULATE_NBP_COMMENT}[program:simulate_nbp]
${SIMULATE_NBP_COMMENT}command=${VENV_BIN}/python logger/utils/simulate_data.py --config test/NBP1406/simulate_NBP1406.yaml
${SIMULATE_NBP_COMMENT}directory=${INSTALL_ROOT}/openrvdas
${SIMULATE_NBP_COMMENT}autostart=${AUTOSTART_SIMULATE_NBP}
${SIMULATE_NBP_COMMENT}autorestart=true
${SIMULATE_NBP_COMMENT}startretries=3
${SIMULATE_NBP_COMMENT}killasgroup=true
${SIMULATE_NBP_COMMENT}stderr_logfile=/var/log/openrvdas/simulate_nbp.stderr
${SIMULATE_NBP_COMMENT}stderr_logfile_maxbytes=${STDERR_LOGFILE_MAXBYTES}
${SIMULATE_NBP_COMMENT}stderr_logfile_maxbackups=${STDERR_LOGFILE_MAXBACKUPS}
${SIMULATE_NBP_COMMENT}user=$RVDAS_USER

${SIMULATE_NBP_COMMENT}[group:simulate]
${SIMULATE_NBP_COMMENT}programs=simulate_nbp
EOF
    sudo cp $TEMP_FILE $SIMULATE_FILE
}


###########################################################################
###########################################################################
# CentOS/RHEL ONLY - Set up firewall daemon and open relevant ports
function setup_firewall {
    if [ $OS_TYPE == 'MacOS' ] || [ $OS_TYPE == 'Ubuntu' ]; then
        echo "No firewall setup on $OS_TYPE"
        return
    fi

    # All this is CentOS/RHEL only
    yum install -y firewalld
    echo "#####################################################################"
    echo "Setting up firewall ports"
    echo "This could take a while..."

    # Set up the firewall and open some holes in it
    systemctl enable --now firewalld

    firewall-cmd -q --set-default-zone=public
    firewall-cmd -q --permanent --add-port=${SERVER_PORT}/tcp > /dev/null

    # If SSL is enabled, also open the non-SSL port for HTTP→HTTPS redirect
    if [ "$USE_SSL" == 'yes' ] && [ "$NONSSL_SERVER_PORT" != "$SERVER_PORT" ]; then
        firewall-cmd -q --permanent --add-port=${NONSSL_SERVER_PORT}/tcp > /dev/null
    fi

    if [ "$SUPERVISORD_WEBINTERFACE" == 'yes' ]; then
        firewall-cmd -q --permanent --add-port=${SUPERVISORD_WEBINTERFACE_PORT}/tcp > /dev/null
    fi

    if [ ! -z "$TCP_PORTS_TO_OPEN" ]; then
        for PORT in "${TCP_PORTS_TO_OPEN[@]}"
        do
            PORT="$(echo -e "${PORT}" | tr -d '[:space:]')"  # trim whitespace
            echo Opening $PORT/tcp
            firewall-cmd -q --permanent --add-port=$PORT/tcp
        done
    fi

    if [ ! -z "$UDP_PORTS_TO_OPEN" ]; then
        for PORT in "${UDP_PORTS_TO_OPEN[@]}"
        do
            PORT="$(echo -e "${PORT}" | tr -d '[:space:]')"  # trim whitespace
            echo Opening $PORT/udp
            firewall-cmd -q --permanent --add-port=$PORT/udp
        done
    fi

    firewall-cmd -q --reload > /dev/null
    echo "Done setting up firewall"
}


###########################################################################
###########################################################################
# Ubuntu ONLY - Set up ufw and open relevant ports
function setup_ufw {
    if [ $OS_TYPE != 'Ubuntu' ]; then
        echo "No ufw setup on $OS_TYPE"
        return
    fi

    apt-get install -y ufw
    echo "#####################################################################"
    echo "Configuring ufw firewall..."

    ufw --force reset
    ufw default deny incoming
    ufw default allow outgoing

    # Always allow SSH to prevent lockout
    ufw allow ssh

    # Web console port
    ufw allow ${SERVER_PORT}/tcp

    # If SSL is enabled, also open the non-SSL port for HTTP->HTTPS redirect
    if [ "$USE_SSL" == 'yes' ] && [ "$NONSSL_SERVER_PORT" != "$SERVER_PORT" ]; then
        ufw allow ${NONSSL_SERVER_PORT}/tcp
    fi

    # Supervisord web interface
    if [ "$SUPERVISORD_WEBINTERFACE" == 'yes' ]; then
        ufw allow ${SUPERVISORD_WEBINTERFACE_PORT}/tcp
    fi

    if [ ! -z "$TCP_PORTS_TO_OPEN" ]; then
        for PORT in "${TCP_PORTS_TO_OPEN[@]}"
        do
            PORT="$(echo -e "${PORT}" | tr -d '[:space:]')"  # trim whitespace
            echo Opening $PORT/tcp
            ufw allow ${PORT}/tcp
        done
    fi

    if [ ! -z "$UDP_PORTS_TO_OPEN" ]; then
        for PORT in "${UDP_PORTS_TO_OPEN[@]}"
        do
            PORT="$(echo -e "${PORT}" | tr -d '[:space:]')"  # trim whitespace
            echo Opening $PORT/udp
            ufw allow ${PORT}/udp
        done
    fi

    ufw --force enable
    echo "Done configuring ufw"
}




###########################################################################
###########################################################################
###########################################################################
###########################################################################
# Start of actual script
###########################################################################
###########################################################################

# Set OS_TYPE to either MacOS, CentOS or Ubuntu
get_os_type
check_os_supported

# On MacOS, Homebrew cannot run as root, so the script must not be
# invoked as root or via sudo.
if [ "$OS_TYPE" == 'MacOS' ] && [ "$EUID" -eq 0 ]; then
    echo "ERROR: On MacOS this script must not be run as root or via sudo."
    echo "Please run as a regular user: bash utils/install_openrvdas.sh"
    exit 1
fi

# Verify sudo access and keep credentials alive throughout the install.
# This allows the script to run as any user with sudo privileges rather
# than requiring the entire script to be run as root.
if [ "$EUID" -ne 0 ]; then
    echo "This script requires sudo for some operations. Please enter your password if prompted."
    if ! sudo -v; then
        echo "ERROR: Could not obtain sudo privileges. Exiting."
        exit 1
    fi
    # Refresh sudo credentials every 55 seconds in the background so
    # long-running steps (e.g. package installs, pip) don't time out.
    # Use `sudo -v -n` (validate/refresh, no prompt) so the timestamp is
    # explicitly extended rather than just running a no-op command.
    ( while true; do sudo -v -n 2>/dev/null; sleep 55; kill -0 "$$" 2>/dev/null || exit; done ) &
    SUDO_KEEPALIVE_PID=$!
    trap 'kill "$SUDO_KEEPALIVE_PID" 2>/dev/null' EXIT
fi

# Set creation mask so that everything we install is, by default,
# world readable/executable.
umask 022

#########################################################################
#########################################################################
# Install prerequisite packages
echo "#####################################################################"
echo "Installing prerequisite packages..."
echo
install_prereqs

# Read from the preferences file in $PREFERENCES_FILE, if it exists
set_default_variables

echo
echo "#####################################################################"
echo "OpenRVDAS configuration script"
echo

# We don't set hostname on MacOS
if [ $OS_TYPE != 'MacOS' ]; then
    read -p "Name to assign to host ($DEFAULT_HOSTNAME)? " HOSTNAME
    HOSTNAME=${HOSTNAME:-$DEFAULT_HOSTNAME}
    echo "Hostname will be '$HOSTNAME'"
    # Set hostname
    set_hostname $HOSTNAME
fi

# If this script is being run from inside a clone named openrvdas, offer the
# clone's parent as the install root. The installer always installs to
# <root>/openrvdas, so accepting it makes this clone the installation. When
# the parent already is the default, as on a rerun from the installed copy,
# there's nothing to say. Otherwise say what accepting it does to the clone
# (see install_openrvdas): only its location is used, not its state.
SCRIPT_GIT_ROOT=$(git -C "$(dirname "$(realpath "$0")")" rev-parse --show-toplevel 2>/dev/null || true)
if [ -n "$SCRIPT_GIT_ROOT" ] && [ "$(basename "$SCRIPT_GIT_ROOT")" = "openrvdas" ]; then
    CLONE_PARENT=$(dirname "$SCRIPT_GIT_ROOT")
    # Compare physical paths, so a symlinked or trailing-slash default matches
    CURRENT_DEFAULT_ROOT=$(cd "$DEFAULT_INSTALL_ROOT" 2>/dev/null && pwd -P || echo "$DEFAULT_INSTALL_ROOT")
    if [ "$CLONE_PARENT" != "$CURRENT_DEFAULT_ROOT" ]; then
        DEFAULT_INSTALL_ROOT=$CLONE_PARENT
        echo "Running from the clone at $SCRIPT_GIT_ROOT,"
        echo "so the install root defaults to $CLONE_PARENT."
        echo "That makes this clone the installation:"
        echo "  - its origin is set to $DEFAULT_OPENRVDAS_REPO"
        echo "  - it's switched to branch $DEFAULT_OPENRVDAS_BRANCH and updated"
        echo "    (the repository and branch can be changed below)"
        echo "  - it's handed to user $DEFAULT_RVDAS_USER"
        echo "To leave it alone, enter another install root."
        echo
    fi
fi

read -p "OpenRVDAS install root? ($DEFAULT_INSTALL_ROOT) " INSTALL_ROOT
INSTALL_ROOT=${INSTALL_ROOT:-$DEFAULT_INSTALL_ROOT}
echo "Install root will be '$INSTALL_ROOT'"

# Update SSL defaults to reflect the actual install root. Only recompute if
# the value still matches the auto-generated pattern; custom paths are left alone.
if [[ "$DEFAULT_SSL_CRT_LOCATION" == */openrvdas/openrvdas.crt ]]; then
    DEFAULT_SSL_CRT_LOCATION=${INSTALL_ROOT}/openrvdas/openrvdas.crt
fi
if [[ "$DEFAULT_SSL_KEY_LOCATION" == */openrvdas/openrvdas.key ]]; then
    DEFAULT_SSL_KEY_LOCATION=${INSTALL_ROOT}/openrvdas/openrvdas.key
fi

if [[ "$INSTALL_ROOT" == /home/* ]]; then
    echo
    echo "WARNING: Installing under a home directory can cause nginx to fail"
    echo "with 'Permission denied' when connecting to the uwsgi socket."
    echo "Home directories typically have permissions that block nginx (which"
    echo "runs as www-data) from traversing the path to the socket file."
    echo "The recommended install location is /opt."
    echo "If you continue, the installer will add world-execute permission to"
    echo "the home directory to allow nginx to traverse it."
fi
echo
read -p "Repository to install from? ($DEFAULT_OPENRVDAS_REPO) " OPENRVDAS_REPO
OPENRVDAS_REPO=${OPENRVDAS_REPO:-$DEFAULT_OPENRVDAS_REPO}

read -p "Repository branch to install? ($DEFAULT_OPENRVDAS_BRANCH) " OPENRVDAS_BRANCH
OPENRVDAS_BRANCH=${OPENRVDAS_BRANCH:-$DEFAULT_OPENRVDAS_BRANCH}

read -p "HTTP/HTTPS proxy to use ($DEFAULT_HTTP_PROXY)? " HTTP_PROXY
HTTP_PROXY=${HTTP_PROXY:-$DEFAULT_HTTP_PROXY}

[ -z $HTTP_PROXY ] || echo Setting up proxy $HTTP_PROXY
[ -z $HTTP_PROXY ] || export http_proxy=$HTTP_PROXY
[ -z $HTTP_PROXY ] || export https_proxy=$HTTP_PROXY

echo
echo "Will install from github.com"
echo "Repository: '$OPENRVDAS_REPO'"
echo "Branch: '$OPENRVDAS_BRANCH'"

# Create user if they don't exist yet on Linux, but MacOS needs to
# user a pre-existing user, because creating a user is a pain.
echo
echo "#####################################################################"
if [ $OS_TYPE == 'MacOS' ]; then
    read -p "Existing user to set system up for? ($DEFAULT_RVDAS_USER) " RVDAS_USER
# If we're on Linux
elif [ $OS_TYPE == 'CentOS' ] || [ $OS_TYPE == 'Ubuntu' ]; then
    read -p "OpenRVDAS user to create? ($DEFAULT_RVDAS_USER) " RVDAS_USER
fi
RVDAS_USER=${RVDAS_USER:-$DEFAULT_RVDAS_USER}
create_user $RVDAS_USER

if [ $OS_TYPE == 'MacOS' ]; then
    RVDAS_GROUP=wheel
# If we're on Linux
else
    RVDAS_GROUP=$RVDAS_USER
fi

# An activated venv takes over python/pip for everything that user does,
# which is what you want for a dedicated service account and less clearly
# what you want for someone's personal login.
echo
yes_no "Activate the OpenRVDAS venv when $RVDAS_USER logs in?" $DEFAULT_ACTIVATE_VENV_ON_LOGIN
ACTIVATE_VENV_ON_LOGIN=$YES_NO_RESULT

echo
read -p "OpenRVDAS database password for user $RVDAS_USER? ($RVDAS_USER) " RVDAS_DATABASE_PASSWORD
RVDAS_DATABASE_PASSWORD=${RVDAS_DATABASE_PASSWORD:-$RVDAS_USER}

#########################################################################
#########################################################################
echo
echo "#####################################################################"
echo "OpenRVDAS can use SSL via secure websockets for off-server access to web"
echo "console and display widgets. If you enable SSL, you will need to either"
echo "have or create SSL .key and .crt files."
echo
echo "If you create a self-signed certificate, users may need to take additional"
echo "steps to connect to the web console and display widgets from their machines'"
echo "browsers. For guidance on this, please see the secure_websockets.md doc in"
echo "this project's docs subdirectory."
echo
yes_no "Use SSL and secure websockets? " $DEFAULT_USE_SSL
USE_SSL=$YES_NO_RESULT

if [ "$USE_SSL" == "yes" ]; then
    echo
    read -p "Port on which to serve web console? ($DEFAULT_SSL_SERVER_PORT) " SSL_SERVER_PORT
    SSL_SERVER_PORT=${SSL_SERVER_PORT:-$DEFAULT_SSL_SERVER_PORT}
    SERVER_PORT=$SSL_SERVER_PORT
    WEBSOCKET_PROTOCOL='wss'

    # Propagate unused variables so they're saved in defaults
    NONSSL_SERVER_PORT=$DEFAULT_NONSSL_SERVER_PORT

    # Get or create SSL keys
    echo
    echo "#####################################################################"
    echo "The OpenRVDAS console, cached data server and display widgets use HTTPS"
    echo "and WSS \(secure websockets\) for communication and require an SSL"
    echo "certificate in the form of .key and .crt files. If you already have such"
    echo "keys on your machine that you wish to use, answer "yes" to the question"
    echo "below, and you will be prompted for their locations. Otherwise answer \"no\""
    echo "and you will be prompted to create a self-signed certificate."
    echo
    yes_no "Do you already have a .key and a .crt file to use for this server?" $DEFAULT_HAVE_SSL_CERTIFICATE
    HAVE_SSL_CERTIFICATE=$YES_NO_RESULT

    # We will sanity check these values later
    if [ $HAVE_SSL_CERTIFICATE == 'yes' ]; then
        read -p "Path and name of .crt file? ($DEFAULT_SSL_CRT_LOCATION) " SSL_CRT_LOCATION
        read -p "Path and name of .key file? ($DEFAULT_SSL_KEY_LOCATION) " SSL_KEY_LOCATION
    else
        read -p "Path and name of .crt file to create? ($DEFAULT_SSL_CRT_LOCATION) " SSL_CRT_LOCATION
        read -p "Path and name of .key file to create? ($DEFAULT_SSL_KEY_LOCATION) " SSL_KEY_LOCATION
    fi
    SSL_CRT_LOCATION=${SSL_CRT_LOCATION:-$DEFAULT_SSL_CRT_LOCATION}
    SSL_KEY_LOCATION=${SSL_KEY_LOCATION:-$DEFAULT_SSL_KEY_LOCATION}
else
    echo
    read -p "Port on which to serve web console? ($DEFAULT_NONSSL_SERVER_PORT) " NONSSL_SERVER_PORT
    NONSSL_SERVER_PORT=${NONSSL_SERVER_PORT:-$DEFAULT_NONSSL_SERVER_PORT}
    SERVER_PORT=$NONSSL_SERVER_PORT
    WEBSOCKET_PROTOCOL='ws'

    # Propagate unused variables so they're saved in defaults
    SSL_SERVER_PORT=$DEFAULT_SSL_SERVER_PORT
    HAVE_SSL_CERTIFICATE=$DEFAULT_HAVE_SSL_CERTIFICATE
    SSL_CRT_LOCATION=$DEFAULT_SSL_CRT_LOCATION
    SSL_KEY_LOCATION=$DEFAULT_SSL_KEY_LOCATION
fi

#########################################################################
#########################################################################
# CentOS/RHEL only: do they want to install/configure firewalld?
INSTALL_FIREWALLD=no
if [ $OS_TYPE == 'CentOS' ]; then
    echo
    echo "#####################################################################"
    echo "The firewalld daemon can be installed and configured to only allow access"
    echo "to ports used by OpenRVDAS."
    echo
    yes_no "Install and configure firewalld?" $DEFAULT_INSTALL_FIREWALLD
    INSTALL_FIREWALLD=$YES_NO_RESULT

    if [ $INSTALL_FIREWALLD == 'yes' ]; then
        echo "The installation script will open port $SERVER_PORT for TCP console access."
        echo "What other ports should be opened for TCP or UDP? (enter comma-separated"
        echo "list of numbers, or hit return to accept the default.)"
        echo
        echo "Note: OpenRVDAS uses UDP ports 6221-6226 for instrument data by default."
        echo "If you skip these, the data pipeline will be blocked by the firewall."
        echo
        IFS=',' read -p "Additional TCP ports to open? " -a TCP_PORTS_TO_OPEN
        IFS=',' read -p "Additional UDP ports to open? (default: 6221,6222,6223,6224,6225,6226) " -a UDP_PORTS_TO_OPEN
        if [ ${#UDP_PORTS_TO_OPEN[@]} -eq 0 ]; then
            UDP_PORTS_TO_OPEN=(6221 6222 6223 6224 6225 6226)
        fi
    fi
fi

#########################################################################
#########################################################################
# Ubuntu only: do they want to install/configure ufw?
INSTALL_UFW=no
if [ $OS_TYPE == 'Ubuntu' ]; then
    echo
    echo "#####################################################################"
    echo "The ufw firewall can be installed and configured to only allow access"
    echo "to ports used by OpenRVDAS."
    echo
    yes_no "Install and configure ufw?" $DEFAULT_INSTALL_UFW
    INSTALL_UFW=$YES_NO_RESULT

    if [ $INSTALL_UFW == 'yes' ]; then
        echo "The installation script will open port $SERVER_PORT for TCP console access."
        echo "What other ports should be opened for TCP or UDP? (enter comma-separated"
        echo "list of numbers, or hit return to accept the default.)"
        echo
        echo "Note: OpenRVDAS uses UDP ports 6221-6226 for instrument data by default."
        echo "If you skip these, the data pipeline will be blocked by the firewall."
        echo
        IFS=',' read -p "Additional TCP ports to open? " -a TCP_PORTS_TO_OPEN
        IFS=',' read -p "Additional UDP ports to open? (default: 6221,6222,6223,6224,6225,6226) " -a UDP_PORTS_TO_OPEN
        if [ ${#UDP_PORTS_TO_OPEN[@]} -eq 0 ]; then
            UDP_PORTS_TO_OPEN=(6221 6222 6223 6224 6225 6226)
        fi
    fi
fi

#########################################################################
#########################################################################
# Start OpenRVDAS as a service?
echo
echo "#####################################################################"
echo "The OpenRVDAS server can be configured to start on boot. If you wish this"
echo "to happen, it will be run/monitored by the supervisord service using the"
echo "configuration file in /etc/supervisord.d/openrvdas.ini."
echo
echo "If you do not wish it to start automatically, it may still be run manually"
echo "from the command line or started via supervisor by running supervisorctl"
echo "and starting processes logger_manager and cached_data_server."
echo
yes_no "Start the OpenRVDAS server on boot? " $DEFAULT_OPENRVDAS_AUTOSTART
OPENRVDAS_AUTOSTART=$YES_NO_RESULT

# Set up simulate_nbp script?
echo
echo "#####################################################################"
echo "For test installations, OpenRVDAS can configure simulated inputs from"
echo "stored data, which will allow you to run the \"NBP1406_cruise.yaml\""
echo "configuration out of the box. This script will be configured to run"
echo "under supervisord as \"simulate:simulate_nbp\"."
echo
yes_no "Do you want to install this script?" $DEFAULT_INSTALL_SIMULATE_NBP
INSTALL_SIMULATE_NBP=$YES_NO_RESULT

if [ $INSTALL_SIMULATE_NBP == 'yes' ]; then
  yes_no "Run simulate:simulate_nbp on boot?" $DEFAULT_RUN_SIMULATE_NBP
  RUN_SIMULATE_NBP=$YES_NO_RESULT
else
  RUN_SIMULATE_NBP=no
fi


#########################################################################
# Port for the CachedDataServer
echo
echo "#####################################################################"
echo "The CachedDataServer holds recent data in memory and serves it to the"
echo "web console and display widgets. Browsers reach it through the web"
echo "server at <hostname>/cds-ws, so this port is internal and does not"
echo "need to be open to the outside. Change it only if something else on"
echo "this machine already uses it."
echo
read -p "Port for the CachedDataServer? ($DEFAULT_CACHED_DATA_SERVER_PORT) " CACHED_DATA_SERVER_PORT
CACHED_DATA_SERVER_PORT=${CACHED_DATA_SERVER_PORT:-$DEFAULT_CACHED_DATA_SERVER_PORT}

echo
echo "The CachedDataServer has no authentication of its own. Unless loggers"
echo "or other tools on other machines connect to it directly (for example"
echo "a CachedDataWriter or CachedDataReader with data_server set to"
echo "<this host>:$CACHED_DATA_SERVER_PORT), it only needs to accept connections"
echo "from this machine. Browsers are unaffected either way: they reach it"
echo "through the web server."
echo
yes_no "Allow other machines to connect to the CachedDataServer directly?" $DEFAULT_CDS_ALLOW_REMOTE
CDS_ALLOW_REMOTE=$YES_NO_RESULT
if [ "$CDS_ALLOW_REMOTE" == "yes" ]; then
    CDS_HOST_ARG=''
else
    CDS_HOST_ARG=' --host localhost'
fi

#########################################################################
# Choose web UI
echo
echo "#####################################################################"
echo "OpenRVDAS includes two web-based console options:"
echo "  django - Classic Django UI (stable, full-featured)"
echo "  react  - New React/FastAPI UI (experimental)"
echo "  none   - No web UI (headless / portability mode)"
echo
read -p "Which web UI would you like to install? (django/react/none) [$DEFAULT_UI_TYPE] " UI_TYPE_INPUT
UI_TYPE=${UI_TYPE_INPUT:-$DEFAULT_UI_TYPE}
# Normalise and validate
case "$UI_TYPE" in
    react|React|REACT) UI_TYPE=react ;;
    none|None|NONE)    UI_TYPE=none  ;;
    *)                 UI_TYPE=django ;;
esac
echo "Web UI: $UI_TYPE"

if [ "$UI_TYPE" == "react" ]; then
    echo
    echo "#####################################################################"
    echo "The React UI's FastAPI backend provides an OpenAPI documentation"
    echo "interface at /docs and /redoc. These are useful for development and"
    echo "debugging, but expose your API surface publicly with no authentication."
    echo
    yes_no "Expose FastAPI OpenAPI docs (/docs, /redoc)? " $DEFAULT_EXPOSE_API_DOCS
    EXPOSE_API_DOCS=$YES_NO_RESULT

    echo
    echo "#####################################################################"
    # The React UI has exactly one account, its admin (#768). Nothing in the
    # UI creates accounts; a lost password is reset from the command line.
    WEB_ADMIN_USER=${DEFAULT_WEB_ADMIN_USER:-$RVDAS_USER}
    WEB_ADMIN_PASS=
    # The database is created (by alembic) before the admin account, so a
    # run that failed between the two - or an older installer whose account
    # step failed - leaves a database with no users. Ask the account tool
    # rather than going by the file. _WEB_USERS is one username per line,
    # "No users", or empty if the tool couldn't be run.
    _WEB_USERS=
    _WEB_DB="${INSTALL_ROOT}/openrvdas/web_backend/db.sqlite3"
    if [ -f "$_WEB_DB" ]; then
        BACKEND_DIR=${INSTALL_ROOT}/openrvdas/web_backend
        BACKEND_VENV=${BACKEND_DIR}/.venv
        if [ -x "$BACKEND_VENV/bin/python" ]; then
            _WEB_USERS=$(backend_users list 2>/dev/null | cut -f1)
        fi
    fi
    if [ -n "$_WEB_USERS" ] && [ "$_WEB_USERS" != "No users" ]; then
        # There is only ever one account; offer it as the default.
        WEB_ADMIN_USER=$(echo "$_WEB_USERS" | head -n 1)
        echo "The React web UI's admin account, '${WEB_ADMIN_USER}', already exists."
        yes_no "Reset the web UI admin password? " no
        if [ "$YES_NO_RESULT" == "yes" ]; then
            read -p "  Admin username? (${WEB_ADMIN_USER}) " _ANSWER
            WEB_ADMIN_USER=${_ANSWER:-$WEB_ADMIN_USER}
            read_web_admin_password
        fi
    elif [ -f "$_WEB_DB" ] && [ -z "$_WEB_USERS" ]; then
        # Setting the login is safe either way: setup_new_ui_backend
        # creates the account if there is none, or resets its password.
        echo "Couldn't check whether the React web UI already has its admin account."
        yes_no "Set the web UI admin login now? " yes
        if [ "$YES_NO_RESULT" == "yes" ]; then
            read -p "  Admin username? (${WEB_ADMIN_USER}) " _ANSWER
            WEB_ADMIN_USER=${_ANSWER:-$WEB_ADMIN_USER}
            read_web_admin_password
        fi
    else
        if [ "$_WEB_USERS" == "No users" ]; then
            echo "The React web UI's database exists, but has no account yet."
        fi
        echo "The React web UI has one account, its admin. Choose its login:"
        read -p "  Admin username? (${WEB_ADMIN_USER}) " _ANSWER
        WEB_ADMIN_USER=${_ANSWER:-$WEB_ADMIN_USER}
        read_web_admin_password
    fi
else
    EXPOSE_API_DOCS=no
    WEB_ADMIN_USER=
    WEB_ADMIN_PASS=
fi

#########################################################################
# Enable Supervisor web-interface?
echo
echo "#####################################################################"
echo "The supervisord service provides an optional web-interface that enables"
echo "operators to start/stop/restart the OpenRVDAS main processes from a web-"
echo "browser."
echo
yes_no "Enable Supervisor Web-interface? " $DEFAULT_SUPERVISORD_WEBINTERFACE
SUPERVISORD_WEBINTERFACE=$YES_NO_RESULT

if [ $SUPERVISORD_WEBINTERFACE == 'yes' ]; then

    read -p "Port on which to serve web interface? ($DEFAULT_SUPERVISORD_WEBINTERFACE_PORT) " SUPERVISORD_WEBINTERFACE_PORT
    SUPERVISORD_WEBINTERFACE_PORT=${SUPERVISORD_WEBINTERFACE_PORT:-$DEFAULT_SUPERVISORD_WEBINTERFACE_PORT}

    echo "Would you like to enable a password on the supervisord web-interface?"
    echo
    yes_no "Enable Supervisor Web-interface user/pass? " $DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH
    SUPERVISORD_WEBINTERFACE_AUTH=$YES_NO_RESULT

    if [ $SUPERVISORD_WEBINTERFACE_AUTH == 'yes' ]; then
        read -p "Username? ($RVDAS_USER) " SUPERVISORD_WEBINTERFACE_USER
        SUPERVISORD_WEBINTERFACE_USER=${SUPERVISORD_WEBINTERFACE_USER:-$RVDAS_USER}

        read -p "Password? ($RVDAS_USER) " SUPERVISORD_WEBINTERFACE_PASS
        SUPERVISORD_WEBINTERFACE_PASS=${SUPERVISORD_WEBINTERFACE_PASS:-$RVDAS_USER}
    fi
fi
echo

#########################################################################
#########################################################################
# Automatic config snapshots (logger_manager --snapshot_dir)
echo "#####################################################################"
echo "The logger manager can save a snapshot of the cruise definition - every"
echo "file it is built from, the code version and the environment - whenever a"
echo "definition is loaded or one of its files changes, as a record of what ran."
echo "Each takes about 200 KB."
echo
yes_no "Take automatic snapshots of the cruise definition?" $DEFAULT_LOGGER_MANAGER_SNAPSHOTS
LOGGER_MANAGER_SNAPSHOTS=$YES_NO_RESULT

# Ask where only if they're wanted, but keep the directory either way, so
# that turning snapshots back on later suggests the same place.
LOGGER_MANAGER_SNAPSHOT_DIR=$DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR
if [ "$LOGGER_MANAGER_SNAPSHOTS" == 'yes' ]; then
    read -p "Directory for snapshots? ($DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR) " LOGGER_MANAGER_SNAPSHOT_DIR
    LOGGER_MANAGER_SNAPSHOT_DIR=${LOGGER_MANAGER_SNAPSHOT_DIR:-$DEFAULT_LOGGER_MANAGER_SNAPSHOT_DIR}
fi
echo

#########################################################################
#########################################################################
# Rotation limits for the stderr of the services supervisord runs. Not
# prompted for - the defaults suit most installs, and the install already asks
# plenty. To change them, edit these in $PREFERENCES_FILE and re-run; they
# will be picked up as the defaults next time. Per-logger stderr is rotated
# separately by logger_manager (--stderr_max_bytes, --stderr_backup_count).
STDERR_LOGFILE_MAXBYTES=${DEFAULT_STDERR_LOGFILE_MAXBYTES}
STDERR_LOGFILE_MAXBACKUPS=${DEFAULT_STDERR_LOGFILE_MAXBACKUPS}

#########################################################################
#########################################################################
# Save defaults in a preferences file for the next time we run.
save_default_variables

#########################################################################
#########################################################################
# Set up OpenRVDAS
echo "#####################################################################"
echo "Fetching and setting up OpenRVDAS code..."
# Expect the following shell variables to be appropriately set:
# INSTALL_ROOT - path where openrvdas/ is
# RVDAS_USER - valid userid
# OPENRVDAS_REPO - path to OpenRVDAS repo
# OPENRVDAS_BRANCH - branch of rep to install
install_openrvdas

#########################################################################
#########################################################################
# Set up virtual env and python-dependent code (Django and uWSGI, etc)
echo "#####################################################################"
echo "Installing virtual environment for Django, uWSGI and other Python-dependent packages."
# Expect the following shell variables to be appropriately set:
# INSTALL_ROOT - path where openrvdas/ is
setup_python_packages

#########################################################################
#########################################################################
# Set up nginx
if [[ "$UI_TYPE" != "none" ]];then
    echo "#####################################################################"
    echo "Setting up NGINX"
    setup_nginx
fi

#########################################################################
#########################################################################
# Create new self-signed SSL certificate, if that's what they want
if [ $USE_SSL == "yes" ]; then
    if [ $HAVE_SSL_CERTIFICATE == 'yes' ]; then
        # We have certs: verify that the files exist, or prompt for new names if they don't
        verify_existing_filename "Please enter location of existing .crt file: " $SSL_CRT_LOCATION
        SSL_CRT_LOCATION=$EXISTING_FILENAME
        verify_existing_filename "Please enter location of existing .key file: " $SSL_KEY_LOCATION
        SSL_KEY_LOCATION=$EXISTING_FILENAME
        save_default_variables  # In case user updated locations
    else
        # We're going to create new certs. Verify that the directory where we're going to
        # create them exists, and check that we're not overwriting an existing one.
        echo "#####################################################################"
        echo "Ready to set up new self-signed SSL certificates:"
        verify_new_filename "Please enter a path and filename for the .crt file: " $SSL_CRT_LOCATION
        SSL_CRT_LOCATION=$NEW_FILENAME
        verify_new_filename "Please enter a path and filename for the .key file: " $SSL_KEY_LOCATION
        SSL_KEY_LOCATION=$NEW_FILENAME
        save_default_variables  # In case user updated locations

        setup_ssl_certificate
    fi
    echo
fi

#########################################################################
#########################################################################
# Set up uwsgi (Django UI only)
if [[ "$UI_TYPE" == "django" ]];then
    echo
    echo "#####################################################################"
    echo "Setting up UWSGI"
    # Expect the following shell variables to be appropriately set:
    # HOSTNAME - name of host
    # INSTALL_ROOT - path where openrvdas/ is
    setup_uwsgi
fi

#########################################################################
#########################################################################
# Set up Django database (always needed — logger_manager uses Django ORM
# regardless of which web UI is selected)
echo
echo "#########################################################################"
echo "Initializing Django database..."
# Expect the following shell variables to be appropriately set:
# RVDAS_USER - valid userid
# RVDAS_DATABASE_PASSWORD - string to use for Django password
setup_django

# Connect uWSGI with our project installation
#########################################################################
#########################################################################
# Set up React/FastAPI UI (react mode only)
if [[ "$UI_TYPE" == "react" ]];then
    echo
    echo "#####################################################################"
    echo "Setting up FastAPI web backend..."
    setup_new_ui_backend

    echo
    echo "#####################################################################"
    echo "Building React web frontend..."
    setup_new_ui_frontend
fi

echo
echo "#####################################################################"
echo "Setting ownership of OpenRVDAS files"

# Make everything accessible to nginx
sudo chmod 755 ${INSTALL_ROOT}/openrvdas
sudo chown -R ${RVDAS_USER} ${INSTALL_ROOT}/openrvdas
sudo chgrp -R ${RVDAS_GROUP} ${INSTALL_ROOT}/openrvdas

# Create openrvdas log and tmp directories. Per-logger stderr goes in the
# loggers/ subdirectory so it isn't interleaved with the stderr of the
# services supervisord runs, whose files sit at the top level.
sudo mkdir -p /var/log/openrvdas/loggers /var/tmp/openrvdas
sudo chown $RVDAS_USER /var/log/openrvdas /var/log/openrvdas/loggers /var/tmp/openrvdas
sudo chgrp $RVDAS_GROUP /var/log/openrvdas /var/log/openrvdas/loggers /var/tmp/openrvdas

# The directory for automatic config snapshots, if they're wanted
if [ "$LOGGER_MANAGER_SNAPSHOTS" == 'yes' ]; then
    sudo mkdir -p "$LOGGER_MANAGER_SNAPSHOT_DIR"
    sudo chown $RVDAS_USER "$LOGGER_MANAGER_SNAPSHOT_DIR"
    sudo chgrp $RVDAS_GROUP "$LOGGER_MANAGER_SNAPSHOT_DIR"
fi

echo
echo "#####################################################################"
echo "Setting up openrvdas service with supervisord"
# Expect the following shell variables to be appropriately set:
# RVDAS_USER - valid username
# INSTALL_ROOT - path where openrvdas/ is found
# OPENRVDAS_AUTOSTART - 'true' if we're to autostart, else 'false'
setup_supervisor

#########################################################################
#########################################################################
# There is deliberately no SELinux step. Every OpenRVDAS service, nginx
# and uwsgi included, is started by supervisord, whose systemd unit has
# no confined type, so they all run as unconfined_service_t and the httpd
# policy never applies to them. The step that used to be here set three
# httpd booleans, labeled the CDS port, and made the whole httpd_t domain
# permissive: none of it affected OpenRVDAS, the last weakened the host,
# and running it without sudo aborted every RHEL-family install made as
# a normal user (#792). Checked on Rocky 9 with SELinux enforcing: the
# Django UI, its static files and the /cds-ws websocket all work through
# nginx with no denials, dontaudit rules included.

# If we've been instructed to set up firewall, do so.
if [ $INSTALL_FIREWALLD == 'yes' ]; then
    setup_firewall
fi

if [ $INSTALL_UFW == 'yes' ]; then
    setup_ufw
fi


# supervisorctl for this platform's supervisord. On Linux through sudo: the
# installing user may not have the socket's group in this login yet.
function run_supervisorctl {
    if [ $OS_TYPE == 'MacOS' ]; then
        "${HOMEBREW_PREFIX}/bin/supervisorctl" -c "${HOMEBREW_PREFIX}/etc/supervisord.conf" "$@"
    else
        sudo supervisorctl "$@"
    fi
}

# The programs supervisord is running, one name per line (group:name for
# programs in a group). Empty when supervisord isn't running.
function supervisord_running_programs {
    run_supervisorctl status 2>/dev/null | awk '$2 == "RUNNING" {print $1}' || true
}

echo
echo "#########################################################################"
echo "Restarting services: supervisor"

# Programs running now are started again after the restart, whatever the
# answer to "start on boot": a rerun shouldn't leave a running system
# stopped. That answer only sets what starts when supervisord does.
RUNNING_BEFORE_INSTALL=$(supervisord_running_programs)

# If we're on MacOS
if [ $OS_TYPE == 'MacOS' ]; then
    # Stop the programs first. 'brew services restart' has launchd stop
    # supervisord, which can end before supervisord has finished stopping
    # its programs (it waits up to stopwaitsecs for each). Each program
    # runs in its own process group, so they outlive it, and the new
    # supervisord then starts a second copy beside them (#847). 'stop all'
    # returns once each program has stopped. It fails when supervisord
    # isn't running yet, as on a first install; the restart then starts it.
    echo "Stopping the programs supervisord runs"
    run_supervisorctl stop all || true
    brew services restart supervisor

# Linux
elif [ $OS_TYPE == 'CentOS' ] || [ $OS_TYPE == 'Ubuntu' ]; then
    sudo mkdir -p /var/run/supervisor/
    sudo chgrp $RVDAS_GROUP /var/run/supervisor

    # CentOS/RHEL
    if [ $OS_TYPE == 'CentOS' ]; then
        sudo systemctl enable supervisord
        sudo systemctl restart supervisord
    else # Ubuntu/Debian
        sudo systemctl enable supervisor
        sudo systemctl restart supervisor
    fi

    if [[ "$UI_TYPE" != "none" ]];then
        # Previous installations used nginx and uwsgi as a service. We need to
        # disable them if they're running.
        echo Disabling legacy services
        sudo systemctl stop nginx 2> /dev/null || echo "nginx not running"
        sudo systemctl disable nginx 2> /dev/null || echo "nginx disabled"
        sudo systemctl stop uwsgi 2> /dev/null || echo "uwsgi not running"
        sudo systemctl disable uwsgi 2> /dev/null || echo "uwsgi disabled"
    fi
fi

if [ -n "$RUNNING_BEFORE_INSTALL" ]; then
    # Wait for the restarted supervisord to answer
    for _ in $(seq 1 30); do
        run_supervisorctl pid > /dev/null 2>&1 && break
        sleep 1
    done
    echo "Starting the programs that were running before the install"
    for program in $RUNNING_BEFORE_INSTALL; do
        # Already running (it starts on boot) is fine. One that can't be
        # started, e.g. because the new configuration doesn't have it, is
        # reported and skipped.
        run_supervisorctl start "$program" || \
            echo "  Couldn't start $program (see the message above)"
    done
fi

# Deactivate the virtual environment - we'll be calling all relevant
# binaries using their venv paths, so don't need it.
deactivate

# Save the RVDAS user a 'source .../activate' on every login, if they
# asked for it. Expects RVDAS_USER and INSTALL_ROOT to be set.
if [ $ACTIVATE_VENV_ON_LOGIN == 'yes' ]; then
    echo
    echo "#####################################################################"
    echo "Adding virtual environment activation to $RVDAS_USER's login script"
    add_venv_to_login_script
fi

echo
echo "#########################################################################"
echo "Installation complete - happy logging!"
echo
echo "OpenRVDAS has been installed to:"
echo "  ${INSTALL_ROOT}/openrvdas"
echo
if [ $ACTIVATE_VENV_ON_LOGIN == 'yes' ]; then
    echo "The virtual environment will be activated the next time $RVDAS_USER"
    echo "logs in. To activate it in this terminal, run:"
else
    echo "To activate the virtual environment in a new terminal, run:"
fi
echo "  source ${INSTALL_ROOT}/openrvdas/venv/bin/activate"
echo

if [ "$OPENRVDAS_AUTOSTART" != 'yes' ] && [ -z "$RUNNING_BEFORE_INSTALL" ]; then
    echo "OpenRVDAS's programs are installed but not running, since they"
    echo "weren't running before the install and aren't set to start on boot."
    echo "To start them, run:"
    if [ $OS_TYPE == 'MacOS' ]; then
        echo "  supervisorctl start all"
    else
        echo "  sudo supervisorctl start all"
    fi
    echo
fi

if [ "$UI_TYPE" == "react" ]; then
    echo "The React web UI has one account, '${WEB_ADMIN_USER}'. Once logged in,"
    echo "it can change its password on the profile page. To reset a lost"
    echo "password, run:"
    web_admin_reset_command "$WEB_ADMIN_USER"
    echo
fi

# Cruise definitions carry their own copy of the CDS address, in the
# data_server variable that logger templates interpolate. The installer has
# no business rewriting a site's cruise files, so say something instead.
if [ "$CACHED_DATA_SERVER_PORT" != '8766' ]; then
    echo "#####################################################################"
    echo "NOTE: the CachedDataServer is configured on port ${CACHED_DATA_SERVER_PORT},"
    echo "not the default 8766."
    echo
    echo "Cruise definitions carry their own copy of that address, in the"
    echo "'data_server' variable that logger templates interpolate. Loggers"
    echo "that write to or read from the CDS will not find it until that"
    echo "variable matches, e.g.:"
    echo
    echo "  variables:"
    echo "    data_server: localhost:${CACHED_DATA_SERVER_PORT}"
    echo
    echo "The sample definitions under test/ still say 8766."
    echo
fi
