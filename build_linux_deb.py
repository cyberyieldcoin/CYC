#!/usr/bin/env python3
"""Build the Ubuntu/Debian amd64 .deb for CYC Core (Linux).

Double-click install (GNOME Software / App Center) or:
    sudo apt install ./cyc-core_1.0.31_amd64.deb
Installs to /opt/cyc-core, adds a "CYC Core" app-menu/desktop icon,
Depends pulls python3-gi + GTK3 + WebKitGTK + OpenCL (ocl-icd-libopencl1, intel-opencl-icd) automatically.
Data directory stays ~/.cyc (unchanged from the tar.gz build).

Usage: python3 build_linux_deb.py [version]   (default: read from src)
Output: ~/workspace/your_files/cyc-core_<version>_amd64.deb
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.expanduser('~/workspace/your_files')


def read_version():
    with open(os.path.join(HERE, 'src', 'linux-shell.py'), encoding='utf-8') as f:
        m = re.search(r"^VERSION = '([^']+)'", f.read(), re.M)
    return m.group(1)


def main():
    version = sys.argv[1] if len(sys.argv) > 1 else read_version()
    tarball = os.path.join(
        HERE, f'CYC-Core-{version}-x86_64-linux-gnu.tar.gz')
    if not os.path.isfile(tarball):
        sys.exit(f'missing {tarball}; run build_linux_package.py first')

    stage = tempfile.mkdtemp(prefix='cyc-deb-')
    try:
        # --- payload: /opt/cyc-core/{bin,lib,doc,README.md,SHA256SUMS} ---
        opt = os.path.join(stage, 'opt', 'cyc-core')
        os.makedirs(opt)
        with tarfile.open(tarball) as tf:
            for member in tf.getmembers():
                # strip leading CYC-Core-<ver>-x86_64-linux-gnu/
                parts = member.name.split('/', 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                member.name = parts[1]
                tf.extract(member, opt, filter='data')
        for name in os.listdir(os.path.join(opt, 'bin')):
            os.chmod(os.path.join(opt, 'bin', name), 0o755)

        # --- /usr/bin/cyc-qt symlink (wrapper resolves symlinks) ---
        usr_bin = os.path.join(stage, 'usr', 'bin')
        os.makedirs(usr_bin)
        os.symlink('/opt/cyc-core/bin/cyc-qt', os.path.join(usr_bin, 'cyc-qt'))

        # --- icons: blue CY coin, hicolor sizes ---
        from PIL import Image
        icon_src = os.path.join(HERE, 'src', 'cyc-coin.png')
        img = Image.open(icon_src).convert('RGBA')
        for size in (512, 256, 128, 64, 48):
            d = os.path.join(stage, 'usr', 'share', 'icons', 'hicolor',
                             f'{size}x{size}', 'apps')
            os.makedirs(d)
            icon_path = os.path.join(d, 'cyc-core.png')
            img.resize((size, size), Image.LANCZOS).save(icon_path)
            os.chmod(icon_path, 0o644)

        # --- desktop entry (app menu + dock; postinst copies to Desktop) ---
        apps = os.path.join(stage, 'usr', 'share', 'applications')
        os.makedirs(apps)
        desktop = f"""[Desktop Entry]
Type=Application
Version=1.0
Name=CYC Core
GenericName=Cryptocurrency Wallet
Comment=Cyber Yield Coin (CYC) Core {version} - local test chain, no real value
Exec=/opt/cyc-core/bin/cyc-qt
Icon=cyc-core
Terminal=false
Categories=Network;Finance;
Keywords=CYC;Cyber Yield Coin;wallet;mining;
StartupNotify=true
StartupWMClass=cyc-core
"""
        desktop_path = os.path.join(apps, 'cyc-core.desktop')
        with open(desktop_path, 'w', encoding='utf-8') as f:
            f.write(desktop)
        os.chmod(desktop_path, 0o644)

        # --- DEBIAN/control + maintainer scripts ---
        debian = os.path.join(stage, 'DEBIAN')
        os.makedirs(debian)
        installed_kb = sum(
            os.lstat(os.path.join(dp, fn)).st_size
            for dp, _, fns in os.walk(stage) for fn in fns) // 1024
        control = f"""Package: cyc-core
Version: {version}
Section: net
Priority: optional
Architecture: amd64
Depends: python3 (>= 3.10), python3-gi, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, ocl-icd-libopencl1, intel-opencl-icd
Installed-Size: {installed_kb}
Maintainer: Cyber Yield Coin
Homepage: https://github.com/cyberyieldcoin/CYC
Description: Cyber Yield Coin (CYC) Core wallet and node
 Native GTK window wallet for the CYC local test chain (no real
 value, not for sale). Click the CYC Core icon to open; closing the
 window stops the node and mining cleanly. Wallet data is kept in
 ~/.cyc and is never removed by uninstalling this package.
"""
        with open(os.path.join(debian, 'control'), 'w', encoding='utf-8') as f:
            f.write(control)

        postinst = """#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
# Put a launchable icon on each real user's Desktop (best effort).
for home in /home/*; do
    [ -d "$home/Desktop" ] || continue
    user=$(basename "$home")
    id "$user" >/dev/null 2>&1 || continue
    cp -f /usr/share/applications/cyc-core.desktop "$home/Desktop/CYC Core.desktop" || continue
    chown "$user" "$home/Desktop/CYC Core.desktop" || true
    chmod 755 "$home/Desktop/CYC Core.desktop" || true
done
exit 0
"""
        postrm = """#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    for home in /home/*; do
        rm -f "$home/Desktop/CYC Core.desktop" || true
    done
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
# ~/.cyc (wallet + chain data) is intentionally left untouched.
exit 0
"""
        for name, body in (('postinst', postinst), ('postrm', postrm)):
            p = os.path.join(debian, name)
            with open(p, 'w', encoding='utf-8') as f:
                f.write(body)
            os.chmod(p, 0o755)

        os.makedirs(OUT_DIR, exist_ok=True)
        # build host umask may make dirs 0770; dpkg-deb requires >=0755
        for dp, dns, _ in os.walk(stage):
            os.chmod(dp, 0o755)
            for dn in dns:
                p = os.path.join(dp, dn)
                if not os.path.islink(p):
                    os.chmod(p, 0o755)
        deb = os.path.join(OUT_DIR, f'cyc-core_{version}_amd64.deb')
        subprocess.run(['dpkg-deb', '--root-owner-group', '--build',
                        stage, deb], check=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    data = open(deb, 'rb').read()
    print(f'{deb}\n{len(data)} bytes\nsha256 {hashlib.sha256(data).hexdigest()}')


if __name__ == '__main__':
    main()
