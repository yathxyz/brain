# brain-wiki, brain's records as web pages to read (docs/wiki.md), as a NixOS
# module: the server, and a timer that writes the copy it shows while brain
# does not answer. The deployment says who may reach it: the server answers
# only requests that carry the sign-in proxy's secret, and the network only
# the addresses in `peers` and `readers`.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.brain-wiki;
  path = lib.types.str;
  # A unit's credentials have a fixed place, so its settings can name them.
  settings = unit:
    pkgs.writeText "${unit}.json" (builtins.toJSON {
      inherit (cfg) listen origin brain start zone host files;
      tokenFile = "/run/credentials/${unit}.service/token";
      proxySecretFile = "/run/credentials/${unit}.service/proxy-secret";
      copy = "/var/lib/brain-wiki";
      inherit (cfg) copyHours askFirst;
    });
  confined = {
    User = "brain-wiki";
    Group = "brain-wiki";
    StateDirectory = "brain-wiki";
    StateDirectoryMode = "0700";
    UMask = "0077";
    IPAddressDeny = "any";
    BindReadOnlyPaths = cfg.files;
    CapabilityBoundingSet = [""];
    LockPersonality = true;
    MemoryDenyWriteExecute = true;
    MemoryMax = "1G";
    NoNewPrivileges = true;
    PrivateDevices = true;
    PrivateTmp = true;
    ProtectClock = true;
    ProtectControlGroups = true;
    ProtectHome = "tmpfs";
    ProtectHostname = true;
    ProtectKernelLogs = true;
    ProtectKernelModules = true;
    ProtectKernelTunables = true;
    ProtectProc = "invisible";
    ProtectSystem = "strict";
    RestrictAddressFamilies = ["AF_INET" "AF_INET6"];
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    SystemCallArchitectures = "native";
    SystemCallFilter = ["@system-service" "~@privileged"];
  };
in {
  options.services.brain-wiki = {
    enable = lib.mkEnableOption "brain-wiki, brain's records as web pages";
    package = lib.mkOption {
      type = lib.types.package;
      description = "The brain package.";
    };
    listen = {
      address = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = "The private address to listen on: loopback, or one only the sign-in proxy can reach.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = 7677;
        description = "The port to listen on.";
      };
    };
    peers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = ["localhost"];
      description = "brain's address and the service's own.";
    };
    readers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "The addresses the sign-in proxy asks from. The job that writes the copy exchanges nothing with them.";
    };
    origin = lib.mkOption {
      type = lib.types.strMatching "https://[a-z0-9.-]+";
      description = "The address readers use. A request for another host is refused.";
    };
    brain = lib.mkOption {
      type = lib.types.str;
      description = "Where brain answers.";
      example = "http://127.0.0.1:7676";
    };
    tokenFile = lib.mkOption {
      type = path;
      description = ''
        A file holding a brain token of the wiki's own: readOnly, cleared for
        no hiding tag. What the token may see, every reader sees.
      '';
    };
    proxySecretFile = lib.mkOption {
      type = path;
      description = "A file holding what the sign-in proxy sends as X-Wiki-Proxy-Secret with every request.";
    };
    start = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "The id of the note the start page shows.";
    };
    zone = lib.mkOption {
      type = lib.types.str;
      default = "UTC";
      description = "The time zone of the dates shown.";
    };
    host = lib.mkOption {
      type = lib.types.str;
      default = config.networking.hostName;
      defaultText = lib.literalExpression "config.networking.hostName";
      description = "The host whose file records can be opened: this one, as brain names it.";
    };
    files = lib.mkOption {
      type = lib.types.listOf path;
      default = [];
      description = "The folders whose files the wiki may hand out, where a file record names them. The user brain-wiki must be able to read them.";
    };
    askFirst = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Whether an HTML note that names a source elsewhere waits for a click before it runs. A note without one runs at once either way.";
    };
    copyEvery = lib.mkOption {
      type = lib.types.str;
      default = "15min";
      description = "How often the copy is looked at, and written anew when a record it names was hidden or removed: also the longest such a record stays in it.";
    };
    copyHours = lib.mkOption {
      type = lib.types.ints.positive;
      default = 24;
      description = "How old the copy may become, in hours, before it is written anew in any case. That asks brain for every record, one by one.";
    };
    after = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "Units to start after, such as the one that brings up the listening address.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !builtins.elem cfg.listen.address ["0.0.0.0" "::" ""];
        message = "services.brain-wiki.listen.address must be one private address, not every address.";
      }
    ];
    users.users.brain-wiki = {
      isSystemUser = true;
      group = "brain-wiki";
      description = "brain-wiki";
    };
    users.groups.brain-wiki = {};

    systemd.services.brain-wiki = {
      description = "brain-wiki, brain's records as web pages";
      wants = cfg.after;
      inherit (cfg) after;
      wantedBy = ["multi-user.target"];
      serviceConfig =
        confined
        // {
          ExecStart = "${cfg.package}/bin/brain-wiki serve ${settings "brain-wiki"}";
          LoadCredential = ["token:${cfg.tokenFile}" "proxy-secret:${cfg.proxySecretFile}"];
          IPAddressAllow = cfg.peers ++ cfg.readers;
          Restart = "always";
          RestartSec = 5;
        };
    };
    systemd.services.brain-wiki-copy = {
      description = "Write the copy brain-wiki shows while brain does not answer";
      wants = cfg.after;
      after = cfg.after ++ ["brain.service"];
      serviceConfig =
        confined
        // {
          Type = "oneshot";
          ExecStart = "${cfg.package}/bin/brain-wiki copy ${settings "brain-wiki-copy"}";
          LoadCredential = ["token:${cfg.tokenFile}"];
          IPAddressAllow = cfg.peers;
          TimeoutStartSec = "1h"; # 3,000 records took 9 minutes on a busy machine
        };
    };
    systemd.timers.brain-wiki-copy = {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnActiveSec = "2min";
        OnUnitActiveSec = cfg.copyEvery;
      };
    };
  };
}
