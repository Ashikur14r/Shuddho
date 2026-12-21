# Sandbox worker container isolation

The worker image uses numeric UID/GID **65532**. Its trusted source remains
root-owned. This avoids the conventional UID 999 used by PostgreSQL service
images. Trusted namespace setup retains its inherited Linux `RLIMIT_NPROC`
limit, because that limit counts unrelated processes sharing a host UID before
the new user namespace exists. The outer container's **64-PID ceiling** bounds
setup, and the immutable launcher lowers both candidate process limits to **1**
before loading project code. Dedicated identity is not a replacement for those
enforced boundaries.

## Container boundary

The mandatory CI lane loads only the named
[`shuddho-sandbox-worker` profile](sandbox-worker.apparmor), and selects it for the
controlled worker container with `--security-opt apparmor=shuddho-sandbox-worker`.
The profile must read back as **enforce**. It does not replace `docker-default`,
change daemon configuration, alter global sysctls, or remove Docker's protected
system paths. The container retains `--cap-drop ALL`, `no-new-privileges`, no
network, 64 PIDs, 768 MiB memory, and one CPU. The existing outer seccomp setup
exception is limited by the AppArmor mount policy and the mandatory inner filter.
Bubblewrap's trusted loopback setup may open a raw `NETLINK_ROUTE` socket in its
new network namespace. The profile permits that socket class while continuing
to deny INET/INET6 raw sockets and packet sockets. Before candidate code starts,
the inner filter denies all `socket` and `socketpair` calls, including UNIX and
NETLINK, as required by `network: none`. It also denies the three `io_uring`
entry points because that interface can create sockets independently.

The profile allows bubblewrap's fixed staging tmpfs, approved Python/runtime and
private snapshot binds, read-only remounts, and two root pivots. Bubblewrap 0.12
also binds `/oldroot/proc/` to the temporary staging root's `/proc/` to resolve
its file-descriptor-based mounts; that staging root is detached at the second
pivot. The profile's capability rules do not grant host capabilities:
bubblewrap obtains only capabilities in its new user namespace. Docker's
proc/sys denials remain. A setup path or operation outside the profile fails
closed and must be reviewed from actual bounded CI diagnostics before any rule
is added.

## Candidate boundary

Bubblewrap retains separate user, PID, IPC, network, UTS and mount namespaces,
clears the environment, and mounts only the reviewed snapshot and minimal Python
runtime. Candidate `/proc` is an empty directory. Mounting a fresh procfs inside
Docker can be rejected by the kernel when Docker masks outer proc entries;
binding the supervisor's procfs into the candidate would expose its processes.
Neither workaround is used: the setup-only bind is not into `/newroot/proc/`.
Programs requiring procfs inspection are outside this Python profile.

After all binds, `/dev/pts`, `/dev`, and `/` are remounted read-only separately.
The remount operation is nonrecursive, so the separate `/tmp` scratch bind stays
writable and remains subject to the existing disk/output monitor and cleanup.
The candidate cannot write files under `/work`, `/repo`, `/proc`, `/dev/shm`, or
the root filesystem.

The immutable Python launcher first lowers hard `RLIMIT_NPROC` to one, sets
`no_new_privs`, and installs a seccomp BPF filter before loading project code. It
supports native 64-bit little-endian x86-64 and AArch64. A foreign architecture,
the x32 syscall bit, or a negative syscall number terminates the process. The
filter denies socket creation, `io_uring`, namespace creation/join, process/thread
creation, old and new mount APIs, root changes, ptrace, cross-process memory
access, and PID-fd stealing. UNIX sockets are not part of this Python profile.
An additional allow-all filter or a subsequent `execve` cannot remove these
restrictions. Unsupported ABI or failed filter setup exits **125**, reserved for
`sandbox_runner_unavailable`; the supervisor must not publish a functional test
receipt for that exit.

This permits bubblewrap to perform trusted setup while preventing candidate
code from creating another user namespace to regain mount capabilities. It does
not require `--disable-userns`, which would write through Docker's read-only
original `/proc/sys/user/max_user_namespaces` path.

## Verification and operation

CI compiles and ADD-loads the exact checked-in AppArmor profile on its disposable
runner. The host helper requires the profile name to be absent, compares the raw
compiled-policy SHA-256 with the kernel's securityfs hash, and observes global
AppArmor enabled/enforce state as well as the per-profile mode. It never replaces
global or existing profiles. A fixed root-owned image entry checks the actual
label, no-new-privileges, zero host capabilities and a fresh read-only root-owned
receipt before dispatching the fixed worker or qualifier. Missing evidence stops
entry. See the [single-profile host contract](../docs/coworker-roadmap/CW10_SINGLE_PROFILE_HOST_ATTESTATION_2026-12-06.md)
for exact receipt, compatibility and operator requirements.

The host helper persists exact image/container ownership, reconciles lost create
acknowledgements and removes the owned container by CID before it accepts image
evidence. Policy unload additionally refuses any retained container using that
profile, including exited or untracked containers, and refuses a changed kernel
hash. An uncertain cleanup keeps the policy loaded. The mandatory CI runs
`tests/test_fly_repository_container.py` without skips.
Controlled fixtures check positive execution, immutable snapshots, private
network/environment, unavailable supervisor processes, all writable-mount
boundaries, process and raw namespace/mount denials, persistence after exec,
failed filter setup, zero-test rejection, timeout, and cleanup before completion.
Only denials from this named profile are retained in the bounded kernel log.

Local subprocess tests exercise the real inner filter and supervisor behavior
with namespace launch substituted. AppArmor compilation with
`apparmor_parser --skip-kernel-load` checks syntax without changing host policy.
Neither is evidence of real Docker/AppArmor isolation. The mandatory exact-image
CI result and authorized staging readbacks remain separate requirements.

Loading this policy on a persistent worker host is an operator action requiring
that host's authorization and qualification. Do not use privileged containers,
host `SYS_ADMIN`, an unconfined/complain AppArmor profile, unmasked outer procfs,
or a skipped container check to make the qualification pass. Keep unqualified
capabilities disabled. Existing arbitrary `unittest` reports remain explicitly
unverified even when these controlled isolation fixtures pass.

## Primary references

- [Docker per-container AppArmor loading and selection](https://docs.docker.com/engine/security/apparmor/).
- [Docker's upstream default profile](https://github.com/moby/profiles/blob/main/apparmor/template.go), whose proc/sys and peer restrictions are preserved here.
- [Bubblewrap 0.12 staging-root setup and detachment](https://github.com/containers/bubblewrap/blob/v0.12.0/bubblewrap.c#L3065-L3108); the Debian [CVE-2026-87766 security tracker](https://security-tracker.debian.org/tracker/CVE-2026-87766) records the fix in 0.12.0.
- [Bubblewrap 0.8 source](https://github.com/containers/bubblewrap/blob/v0.8.0/bubblewrap.c) and [bind/remount implementation](https://github.com/containers/bubblewrap/blob/v0.8.0/bind-mount.c).
- [Bubblewrap loopback setup](https://github.com/containers/bubblewrap/blob/v0.8.0/network.c), including its raw `NETLINK_ROUTE` socket, and [Linux io_uring socket implementation](https://github.com/torvalds/linux/blob/master/io_uring/net.c).
- [Debian bookworm bubblewrap manual](https://manpages.debian.org/bookworm/bubblewrap/bwrap.1.en.html), including nonrecursive `--remount-ro` and `--disable-userns` behavior.
- [Upstream masked-procfs limitation](https://github.com/containers/bubblewrap/issues/738).
- [Linux seccomp filter contract](https://www.kernel.org/doc/html/latest/userspace-api/seccomp_filter.html) and [native syscall tables](https://github.com/torvalds/linux/blob/master/arch/x86/entry/syscalls/syscall_64.tbl).
