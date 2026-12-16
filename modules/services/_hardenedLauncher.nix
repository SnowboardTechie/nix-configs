# Shared hardened-runtime C fork+execve launcher builder for launchd agents
# that need isolated macOS TCC grants (Full Disk Access or Documents access)
# without granting TCC privileges to shared `/bin/bash`.
{ pkgs, lib, config }:
{ name
, runScriptPath
, identifier
, agentLabel
, launcherDir
, warning
}:
assert lib.assertMsg
  (builtins.match "[A-Za-z][A-Za-z0-9-]*" name != null)
  "_hardenedLauncher: name must be an identifier-safe slug: ${name}";
assert lib.assertMsg
  (builtins.match "/[A-Za-z0-9._/+-]+" runScriptPath != null)
  "_hardenedLauncher: runScriptPath must be a plain safe path: ${runScriptPath}";
let
  varPrefix = lib.replaceStrings [ "-" ] [ "_" ] name;
  homeDir = "/Users/${config.system.primaryUser}";
  launcherSource = ''
    #include <errno.h>
    #include <signal.h>
    #include <stdio.h>
    #include <sys/wait.h>
    #include <unistd.h>

    static volatile sig_atomic_t g_child = -1;

    static void forward_signal(int sig) {
      pid_t pid = (pid_t)g_child;
      if (pid > 0) {
        kill(pid, sig);
      }
    }

    int main(void) {
      sigset_t mask, oldmask;
      sigemptyset(&mask);
      sigaddset(&mask, SIGTERM);
      sigaddset(&mask, SIGINT);
      sigaddset(&mask, SIGHUP);
      if (sigprocmask(SIG_BLOCK, &mask, &oldmask) != 0) {
        perror("sigprocmask");
        return 1;
      }

      pid_t pid = fork();
      if (pid < 0) {
        perror("fork");
        return 1;
      }
      if (pid == 0) {
        sigprocmask(SIG_SETMASK, &oldmask, NULL);
        char *const args[] = { "/bin/bash", "${runScriptPath}", NULL };
        char *const envp[] = { "PATH=/usr/bin:/bin:/usr/sbin:/sbin", NULL };
        execve(args[0], args, envp);
        perror("execve");
        _exit(127);
      }

      g_child = pid;
      struct sigaction sa;
      sa.sa_handler = forward_signal;
      sigemptyset(&sa.sa_mask);
      sa.sa_flags = SA_RESTART;
      sigaction(SIGTERM, &sa, NULL);
      sigaction(SIGINT, &sa, NULL);
      sigaction(SIGHUP, &sa, NULL);
      if (sigprocmask(SIG_SETMASK, &oldmask, NULL) != 0) {
        perror("sigprocmask");
      }

      int status = 0;
      while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
          perror("waitpid");
          return 1;
        }
      }
      if (WIFEXITED(status)) return WEXITSTATUS(status);
      if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
      return 1;
    }
  '';
  binName = "${name}-launcher";
  launcher = pkgs.runCommand binName
    {
      nativeBuildInputs = [ pkgs.stdenv.cc ];
      passAsFile = [ "launcherSource" ];
      inherit launcherSource;
    }
    ''
      mkdir -p "$out/bin"
      cp "$launcherSourcePath" main.c
      cc -O2 -Wall -Wextra -Werror main.c -o "$out/bin/${binName}"
    '';
  launcherSignArgs = [ "--force" "--sign" "-" "--options" "runtime" "--identifier" identifier ];
  launcherRevision = builtins.substring 0 32 (builtins.hashString "sha256" "${launcherSource}\n${lib.concatStringsSep " " launcherSignArgs}\n");
  launcherPath = "${launcherDir}/launcher";
  launcherStamp = "${launcherDir}/launcher.rev";
  revVar = "${varPrefix}_current_rev";
  existedVar = "${varPrefix}_existed";
  uidVar = "${varPrefix}_uid";
in
{
  inherit launcherPath;
  activation = lib.mkAfter ''
    /usr/bin/install -d -m 0755 -o root -g wheel "${launcherDir}"
    ${revVar}=$(/bin/cat "${launcherStamp}" 2>/dev/null || true)
    if [ ! -x "${launcherPath}" ] || [ "''$${revVar}" != "${launcherRevision}" ]; then
      ${existedVar}=0
      if [ -e "${launcherPath}" ]; then
        ${existedVar}=1
      fi
      /bin/rm -f "${launcherPath}.tmp" "${launcherStamp}.tmp"
      /usr/bin/install -m 0755 -o root -g wheel "${launcher}/bin/${binName}" "${launcherPath}.tmp"
      /usr/bin/codesign ${lib.escapeShellArgs launcherSignArgs} "${launcherPath}.tmp"
      /bin/mv -f "${launcherPath}.tmp" "${launcherPath}"
      printf '%s\n' "${launcherRevision}" > "${launcherStamp}.tmp"
      /usr/sbin/chown root:wheel "${launcherStamp}.tmp"
      /bin/chmod 0644 "${launcherStamp}.tmp"
      /bin/mv -f "${launcherStamp}.tmp" "${launcherStamp}"
      ${uidVar}=$(/usr/bin/id -u ${lib.escapeShellArg config.system.primaryUser} 2>/dev/null || true)
      if [ -n "''$${uidVar}" ]; then
        /bin/launchctl bootout "gui/''$${uidVar}/${agentLabel}" >/dev/null 2>&1 || true
        # Wait up to 70s for bootout so userLaunchd reloads a fresh cdhash.
        for _ in $(/usr/bin/seq 1 140); do
          /bin/launchctl print "gui/''$${uidVar}/${agentLabel}" >/dev/null 2>&1 || break
          /bin/sleep 0.5
        done
      fi
      /bin/rm -f ${lib.escapeShellArg "${homeDir}/Library/LaunchAgents/${agentLabel}.plist"}
      if [ "''$${existedVar}" = 1 ]; then
        echo "WARNING: ${name} launcher updated at ${launcherPath}; ${warning}" >&2
      fi
    fi
  '';
}
