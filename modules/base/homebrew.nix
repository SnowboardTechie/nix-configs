# Base module: Homebrew configuration
# Provides Homebrew infrastructure and darwin-only packages.
# Feature modules (zsh.nix, git.nix, editors.nix, cli-tools.nix) contribute
# additional brews/casks via their darwin aspects.
# Note: Homebrew is darwin-only, no nixos aspect needed
{ ... }:
{
  flake.modules.darwin.homebrew = { config, lib, ... }: {
    homebrew = {
      enable = true;

      onActivation = {
        autoUpdate = true;
        cleanup = "zap";
        upgrade = true;
      };

      # Common Homebrew taps
      taps = [
        "anomalyco/tap"
        "xiaolai/tap"
      ];

      # Darwin-only packages (no NixOS equivalent)
      brews = [
        "ca-certificates"
      ];

      # Common Homebrew casks (GUI applications)
      casks = [
        "anomalyco/tap/hex" # Local voice dictation — anoma.ly/hex
        "calendr" # Next meeting + countdown in the menu bar — github.com/pakerwreah/Calendr
        "font-meslo-lg-nerd-font"
        "obsidian"
        "xiaolai/tap/vmark" # Local-first Markdown & plain-text workspace — github.com/xiaolai/vmark
        "yaak"
      ];
    };

    # === Re-pin launchd agents to their upgraded Homebrew binaries ===
    #
    # `onActivation.upgrade` above replaces brew binaries in place. The plists
    # for agents pointing at those binaries don't change, so nix-darwin's
    # userLaunchd phase leaves the jobs alone -- and launchd pins each job to
    # the cdhash of the binary present when the job was bootstrapped. Homebrew
    # kegs are ad-hoc signed (`Signature=adhoc`, TeamIdentifier not set), so
    # every upgrade mints a fresh cdhash, the pin goes stale, and the job dies
    # with `EX_CONFIG` (78) / `job state = spawn failed` on its next respawn --
    # permanently, since KeepAlive just retries the same rejected exec.
    #
    # `launchctl kickstart` cannot fix this: it restarts a job without
    # re-registering it. Only bootout + bootstrap re-reads the plist and takes
    # a fresh cdhash.
    #
    # This lives in postActivation because nix-darwin composes a fixed phase
    # order in which `homebrew` is second to last; anything earlier (notably
    # `extraActivation`) runs before the upgrade it is meant to react to. See
    # modules/services/AGENTS.md for the full phase list.
    #
    # Ollama lost ~70 minutes to exactly this on 2026-09-19.
    system.activationScripts.postActivation.text = lib.mkAfter (
      let
        homeDir = "/Users/${config.system.primaryUser}";

        isBrewBacked = agent:
          let args = agent.serviceConfig.ProgramArguments or null;
          in args != null && lib.any (lib.hasPrefix "/opt/homebrew") args;

        brewAgents = lib.attrNames
          (lib.filterAttrs (_name: isBrewBacked) config.launchd.user.agents);
      in
      lib.optionalString (brewAgents != [ ]) ''
        # === re-pin brew-backed launchd agents ===
        # Only bootout + bootstrap when the Homebrew binary's cdhash/inode
        # actually changed since the last pin or the job is not currently
        # running; otherwise unchanged services (notably Loki, which takes ~15s
        # to become ready after a restart) stay up across routine rebuilds.
        brew_agent_uid=$(/usr/bin/id -u ${config.system.primaryUser})
        brew_pin_dir="/var/db/nix-darwin-homebrew-pins"
        /usr/bin/install -d -m 0755 "$brew_pin_dir"
        # shellcheck disable=SC2043 # generated list may hold a single agent
        for brew_agent in ${lib.escapeShellArgs brewAgents}; do
          brew_agent_label="org.nixos.$brew_agent"
          brew_agent_plist="${homeDir}/Library/LaunchAgents/$brew_agent_label.plist"
          [ -f "$brew_agent_plist" ] || continue

          brew_agent_bin=$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$brew_agent_plist" 2>/dev/null || true)
          brew_agent_fp=""
          case "$brew_agent_bin" in
            /opt/homebrew/*)
              if [ -e "$brew_agent_bin" ]; then
                brew_agent_codesign=$(/usr/bin/codesign -dvvv "$brew_agent_bin" 2>&1 || true)
                brew_agent_cdhash=$(printf '%s\n' "$brew_agent_codesign" | /usr/bin/awk -F= '/^CDHash=/ && !seen { print $2; seen = 1 }')
                brew_agent_stat=$(/usr/bin/stat -L -f '%d:%i:%m:%z' "$brew_agent_bin" 2>/dev/null || true)
                if [ -n "$brew_agent_stat" ]; then
                  brew_agent_fp="$brew_agent_bin|$brew_agent_cdhash|$brew_agent_stat"
                fi
              fi
              ;;
          esac
          brew_agent_pin_file="$brew_pin_dir/$brew_agent_label"
          brew_agent_prev=$(/bin/cat "$brew_agent_pin_file" 2>/dev/null || true)
          brew_agent_print=$(/bin/launchctl print "gui/$brew_agent_uid/$brew_agent_label" 2>/dev/null || true)
          if [ -n "$brew_agent_fp" ] && [ "$brew_agent_fp" = "$brew_agent_prev" ] \
            && printf '%s\n' "$brew_agent_print" | /usr/bin/grep -E '^[[:space:]]*job state = running$' >/dev/null; then
            echo "Homebrew binary unchanged and $brew_agent_label running; skipping re-pin."
            continue
          fi

          echo "Re-pinning $brew_agent_label to its current Homebrew binary..."
          /bin/launchctl bootout "gui/$brew_agent_uid/$brew_agent_label" >/dev/null 2>&1 || true

          # bootout is asynchronous; bootstrapping while the old job is still
          # leaving the domain fails with EBUSY. Wait for it to actually go, for
          # up to 70 s: an agent may take its whole ExitTimeOut to stop (the
          # longest is 60 s). A 2 s wait left pi-durable-sgg unloaded on
          # 2026-11-17, when it took 17 s to stop in the middle of a task.
          brew_agent_waited=0
          while /bin/launchctl print "gui/$brew_agent_uid/$brew_agent_label" >/dev/null 2>&1; do
            [ "$brew_agent_waited" -ge 140 ] && break
            /bin/sleep 0.5
            brew_agent_waited=$((brew_agent_waited + 1))
          done

          if /bin/launchctl bootstrap "gui/$brew_agent_uid" "$brew_agent_plist"; then
            if [ -n "$brew_agent_fp" ]; then
              printf '%s\n' "$brew_agent_fp" > "$brew_agent_pin_file"
            else
              /bin/rm -f "$brew_agent_pin_file"
            fi
          else
            echo "  WARNING: could not bootstrap $brew_agent_label" >&2
          fi
        done
      ''
    );
  };
}
