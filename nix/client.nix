# The brain command line on a host where the owner and their agents work,
# pointed at a brain service elsewhere (server.nix). `brain` prefers a stored
# sign-in at the terminal. Agent launchers, including the wake hook below,
# set BRAIN_AGENT so `brain` uses only the agent token. `brain --owner` uses
# the owner's token where the host has it, or the stored sign-in otherwise.
# If both are readable by the same user, that split guards against mistakes,
# not against a hostile agent.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.programs.brain;
  user = cfg.importSessions.user;
  # Codex's memory snapshot at every session start, resume and compaction,
  # like Claude's. A hook in requirements.toml is managed, so Codex runs it
  # without asking each user to trust it.
  codexBrainWake = pkgs.writeShellScript "codex-brain-wake" ''
    BRAIN_AGENT=1 /run/current-system/sw/bin/brain wake 2>&1 \
      || echo "brain wake failed (above): memory was not loaded this session; that is not an empty memory."
  '';
  loginConfig = pkgs.writeText "brain-login.json" (builtins.toJSON cfg.login);
  brainCommand = pkgs.writeShellScriptBin "brain" ''
    export BRAIN_URL=''${BRAIN_URL:-${lib.escapeShellArg cfg.url}}
    ${lib.optionalString (cfg.tokenFile != null) ''
      export BRAIN_TOKEN_FILE=''${BRAIN_TOKEN_FILE:-${lib.escapeShellArg cfg.tokenFile}}
    ''}
    ${lib.optionalString (cfg.login != null) ''
      export BRAIN_LOGIN_CONFIG=''${BRAIN_LOGIN_CONFIG:-${loginConfig}}
    ''}
    ${lib.optionalString (cfg.ownerTokenFile != null) ''
      export BRAIN_OWNER_TOKEN_FILE=''${BRAIN_OWNER_TOKEN_FILE:-${lib.escapeShellArg cfg.ownerTokenFile}}
    ''}
    ${lib.optionalString (cfg.noteTags != []) ''
      # Set, even to nothing, it is left as it is: BRAIN_NOTE_TAGS= makes notes with no tags.
      export BRAIN_NOTE_TAGS=''${BRAIN_NOTE_TAGS-${lib.escapeShellArg (lib.concatStringsSep " " cfg.noteTags)}}
    ''}
    exec ${cfg.package}/bin/brain "$@"
  '';
  stateDir = "${config.users.users.${user}.home}/.local/state/brain";
  codexRequirements = (pkgs.formats.toml {}).generate "codex-requirements.toml" {
    hooks.SessionStart = [
      {
        hooks = [
          {
            type = "command";
            command = "${codexBrainWake}";
            timeout = 15;
            # wake is at most 96 lines and 20,000 bytes; the default limit (about 2,500
            # tokens) would swap it for a preview and a file path.
            additionalContextLimit = 0;
          }
        ];
      }
    ];
  };
in {
  options.programs.brain = {
    enable = lib.mkEnableOption "the brain command line";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../package.nix {};
      description = "The brain package.";
    };
    url = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:7676";
      description = "The service's URL, unless BRAIN_URL says otherwise.";
    };
    tokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        A file holding the token `brain` uses: the agents', where the owner
        has one of their own (ownerTokenFile). Whoever runs `brain` must be
        able to read it. A stored sign-in (login) comes before it, except
        under BRAIN_AGENT.
      '';
    };
    ownerTokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "A file holding the owner's token, for `brain --owner`. The owner must be able to read it.";
    };
    login = lib.mkOption {
      default = null;
      description = "Public client settings for browser-assisted terminal sign-in. Off when null.";
      type = lib.types.nullOr (lib.types.submodule {
        options = {
          publicBaseUrl = lib.mkOption {
            type = lib.types.nonEmptyStr;
            description = "Public HTTPS base URL for brain's callback, poll and signed-in API calls.";
          };
          authorizationUrl = lib.mkOption {
            type = lib.types.nonEmptyStr;
            description = "The provider's authorization endpoint for this client.";
          };
          tokenUrl = lib.mkOption {
            type = lib.types.nonEmptyStr;
            description = "The provider's token endpoint for this client.";
          };
          clientId = lib.mkOption {
            type = lib.types.nonEmptyStr;
            description = "Provider client ID registered as public, with PKCE S256 and no secret.";
          };
          scopes = lib.mkOption {
            type = lib.types.nonEmptyListOf lib.types.nonEmptyStr;
            description = "OAuth scopes to request, including the scope brain requires for this client.";
          };
          revocationUrl = lib.mkOption {
            type = lib.types.nullOr lib.types.nonEmptyStr;
            default = null;
            description = "Optional provider endpoint where logout revokes the refresh token.";
          };
        };
      });
    };
    noteTags = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = ''
        The tags `brain new` gives a note when none are named with -t
        (BRAIN_NOTE_TAGS, unless the environment sets it).
      '';
    };
    codexWake = lib.mkEnableOption "brain's memory snapshot at the start of every Codex session (/etc/codex/requirements.toml)";
    importSessions.user = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Whose Claude Code, Codex and omp sessions an hourly `brain import` reads, as that user.";
    };
    importSessions.tags = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      description = ''
        The tags the imported sessions and their messages carry; it has no
        default. With a hiding tag (services.brain.hiding), only the tokens
        cleared for it read them, and brain refuses the import unless the
        host's agent token (tokenFile), which it sends with, is cleared for
        it too. With none, every client of brain reads them.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = user == null || cfg.tokenFile != null;
        message = "programs.brain.importSessions.user requires tokenFile for its unattended imports.";
      }
    ];

    environment.etc."codex/requirements.toml" = lib.mkIf cfg.codexWake {source = codexRequirements;};

    environment.systemPackages = [brainCommand];

    # Reads the logs in the user's home as the user, keeping only its state there.
    systemd.tmpfiles.rules =
      lib.optional (user != null) "d ${stateDir} 0700 ${user} ${config.users.users.${user}.group} -";
    systemd.services.brain-import = lib.mkIf (user != null) {
      description = "Import coding sessions into brain";
      wants = ["network-online.target"];
      after = ["network-online.target"];
      serviceConfig = {
        Type = "oneshot";
        User = user;
        ExecStart = "${brainCommand}/bin/brain import" + lib.concatMapStrings (tag: " --tag ${lib.escapeShellArg tag}") cfg.importSessions.tags;
        # Unattended: BRAIN_AGENT keeps it on the static token, not a sign-in that expires.
        Environment = ["XDG_STATE_HOME=${config.users.users.${user}.home}/.local/state" "BRAIN_AGENT=1"];
        Nice = 10;
        IOSchedulingClass = "idle";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = "read-only";
        ReadWritePaths = [stateDir];
        RestrictAddressFamilies = ["AF_INET" "AF_INET6" "AF_UNIX"];
      };
    };
    systemd.timers.brain-import = lib.mkIf (user != null) {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnCalendar = "hourly";
        RandomizedDelaySec = "5m";
        Persistent = true;
      };
    };
  };
}
