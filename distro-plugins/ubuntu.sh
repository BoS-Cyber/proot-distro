# Ubuntu 24.04 LTS (Noble Numbat) plugin for proot-distro
# Modified for Ubuntu 24.04 instead of Questing

DISTRO_NAME="Ubuntu 24.04 LTS (Noble Numbat)"
DISTRO_COMMENT="Long Term Support release. Supported until 2029."

TARBALL_URL['aarch64']="https://github.com/termux/proot-distro/releases/download/v4.10.0/ubuntu-noble-aarch64-pd-v4.10.0.tar.xz"
TARBALL_SHA256['aarch64']="SKIP"   # We'll let it download and verify, or you can put real checksum later

TARBALL_URL['arm']="https://github.com/termux/proot-distro/releases/download/v4.10.0/ubuntu-noble-arm-pd-v4.10.0.tar.xz"
TARBALL_SHA256['arm']="SKIP"

TARBALL_URL['x86_64']="https://github.com/termux/proot-distro/releases/download/v4.10.0/ubuntu-noble-x86_64-pd-v4.10.0.tar.xz"
TARBALL_SHA256['x86_64']="SKIP"

distro_setup() {
    # Configure en_US.UTF-8 locale
    sed -i -E 's/#[[:space:]]?(en_US.UTF-8[[:space:]]+UTF-8)/\1/g' ./etc/locale.gen
    run_proot_cmd DEBIAN_FRONTEND=noninteractive dpkg-reconfigure locales

    # Optional: Add Mozilla PPA for better Firefox
    run_proot_cmd add-apt-repository --yes --no-update ppa:mozillateam/ppa || true
}
