# Superwhisper: dictation and meeting notes, with meeting audio kept a week.
#
# Superwhisper records meetings to <appFolder>/superwhisper/recordings/<epoch>/:
# meta.json holds the summary, notes and transcript, output.ogg the audio.
# The notes and transcripts are what Bryan works from; nobody's voice should
# stay on disk past `audioRetentionDays`. Superwhisper's own "Keep recordings
# for" setting can't do that: it deletes the whole folder, notes included.
# So a daily launchd agent deletes only meeting audio past the limit
# (scripts/superwhisper-audio-prune.sh). Keep the app's setting longer than
# the meeting history you want.
#
# The app folder must sit outside ~/Documents: launchd agents can't read
# ~/Documents (macOS privacy), and on these Macs Documents is in iCloud Drive.
# The module sets the app's `appFolderDirectory` preference; when that changes,
# move the existing `superwhisper` folder there with the app quit.
#
# Darwin only in practice: Superwhisper has no Linux app, so the NixOS aspect
# is an intentional no-op.
{ inputs, ... }:
{
  flake.modules.darwin.superwhisper = { config, lib, pkgs, ... }:
    let
      cfg = config.services.superwhisper;
      home = "/Users/${config.system.primaryUser}";
      prune = pkgs.writeShellApplication {
        name = "superwhisper-audio-prune";
        runtimeInputs = [ pkgs.jq ];
        text = builtins.readFile ../../scripts/superwhisper-audio-prune.sh;
      };
    in
    {
      options.services.superwhisper = {
        enable = lib.mkEnableOption "Superwhisper with meeting audio pruned after a week";

        appFolder = lib.mkOption {
          type = lib.types.str;
          default = "${home}/Library/Superwhisper";
          description = "Superwhisper's app folder (holds superwhisper/recordings); must not be under ~/Documents";
        };

        audioRetentionDays = lib.mkOption {
          type = lib.types.ints.positive;
          default = 7;
          description = "Days to keep a meeting's audio; its notes and transcript stay";
        };
      };

      config = lib.mkIf cfg.enable {
        assertions = [{
          assertion = !(lib.hasPrefix "${home}/Documents" cfg.appFolder);
          message = "services.superwhisper.appFolder must be outside ~/Documents: launchd agents can't read it, so meeting audio would never be pruned";
        }];

        homebrew.casks = [ "superwhisper" ];

        system.defaults.CustomUserPreferences."com.superduper.superwhisper".appFolderDirectory = cfg.appFolder;

        # Hex was replaced by Superwhisper on 2026-12-09. Homebrew's
        # `cleanup = "zap"` would remove a still-installed Hex with its zap
        # stanza, deleting ~/Library/Application Support/hex (every Hex
        # meeting). extraActivation runs before the homebrew phase, so a plain
        # uninstall here leaves that data for the archive.
        system.activationScripts.extraActivation.text = lib.mkAfter ''
          # === superwhisper: retire Hex without zap ===
          if [ -d "${config.homebrew.prefix}/Caskroom/hex" ]; then
            echo "Uninstalling Hex without zap so its meeting data stays..."
            /usr/bin/su - ${config.system.primaryUser} -c \
              '${config.homebrew.prefix}/bin/brew uninstall --cask hex' || true
          fi
        '';

        launchd.user.agents.superwhisper-audio-prune.serviceConfig = {
          ProgramArguments = [
            "${prune}/bin/superwhisper-audio-prune"
            "${cfg.appFolder}/superwhisper/recordings"
            (toString cfg.audioRetentionDays)
          ];
          RunAtLoad = true;
          StartCalendarInterval = [{ Hour = 4; Minute = 15; }];
          StandardOutPath = "/tmp/superwhisper-audio-prune.log";
          StandardErrorPath = "/tmp/superwhisper-audio-prune.log";
        };
      };
    };

  flake.modules.nixos.superwhisper = { ... }: { };
}
