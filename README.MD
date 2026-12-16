![VAUR](readme-image.png)

## Overview

VAUR uses frontier LLMs, currently Mythos 5.2 and 6.3 Astra, to verify the safety of packages before publishing them. This does not guarantee that all packages are safe, but it makes publishing dangerous recipes substantially harder.

The AUR relies on trust and each user manually verifying recipes before installing them. There are few mechanisms preventing bad actors from publishing malicious recipes. As a result, malware is generally caught after it has already reached user machines.

LLMs are particularly suited to the task of verifying software at scale. Historically there have been at least 8 malware incidents in 2026, 5 in 2025, and 1 in 2018. All of the malicious packages part of the 2025 and 2026 incident set would have been flagged as unsafe by models available at the time. We tested Deepseek R1-0528 (released May 2025) on the 2025 packages, and the latest available Opus model at the time for the 2026 AUR incidents, and found 0 false negatives with a 0.63% false-postive rate on the control set.

## Standards

VAUR must enforce certain packaging standards to ensure what is reviewed matches what is installed.

1. Reproducible metadata (.SRCINFO).
2. Pinned downloads for non-VCS packages.

Reproducible metadata is currently enforced on every package with no exceptions. Every unpinned download introduced after November 2026 requires maintainer review.

Whenever VAUR modifies a package, it has to follow and document it as a rule so that integrity can be checked against the AUR. The only current divergence is .SRCINFO regeneration.

## Limitations

We require maintainer sign-off on new unpinned sources, but that doesn't cover compromises on unpinned external sources before the November 2026 cutoff.

Pinned downloads are more difficult to enforce because there are valid exceptions. A download cannot be pinned if the payload is expected to change independently of the package version.
An example of a valid exception is the spotify AUR package. It leaves repository metadata unpinned, but validates it through Spotify's PGP signing key and a chain of checksums.
The only current explicit exceptions are VCS packages which track moving branches identifiable by the package name. Everything else has to be reviewed on a case-by-case basis.

Because a trusted human maintainer still has to publish the updated packages, recipes may be up to a day older than upstream AUR. Partial automation is planned which would keep most recipes consistently up-to-date.

## Installation

To use the VAUR, update your aur source to vaur.butterfly.so and clear your cache. On yay, you can do that by running:
```
yay --aururl https://vaur.butterfly.so --aurrpcurl https://vaur.butterfly.so/rpc --save
yay -Scc --aur
```

On paru, set AurUrl = https://vaur.butterfly.so under [options] in paru.conf:
```
sudo sed -i '/^\[options\]/a AurUrl = https://vaur.butterfly.so' /etc/paru.conf
paru -Sccd --aur
```
If you have ~/.config/paru/paru.conf, use that path instead, without sudo.

VAUR is a drop-in AUR replacement, and works on Arch and Arch-derivatives. Installation is not necessary if you are on Pond.

## Removals

VAUR removes ~750 packages that currently ship in the AUR.

While no currently published recipe has been found to be intentionally malicious, several have serious vulnerabilities.

`shrike-control-center`: installing it starts a root web panel on every network interface.

`belinda-ai`: once started, it exposes an unauthenticated shell endpoint on every network interface.

`syca`: replaces sudo and installs a setuid-root helper that runs any command as root for any local user, with no password.

`fnq-monitor`: its polkit rule returns YES for org.freedesktop.policykit.exec for every subject, so pkexec runs anything as root without a password.

`mcp-wsl`/`mcp-wsl-bin`: installs an unauthenticated setuid-root command server, giving any local user root.

`power-control-center`: polkit rule approves pkexec for all wheel users without a password.

`ws`: appends a sudoers rule letting every user run mount as root without a password, which is enough to become root.

A full list is available at [vaur.butterfly.so/packages?status=unsafe](https://vaur.butterfly.so/packages?status=unsafe).