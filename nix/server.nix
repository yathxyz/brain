# The brain service and its database, as a NixOS module. It knows nothing of
# the hosts it runs on: the deployment (example.nix, say) says
# where it listens, which tokens exist and where their files are, and which
# backup role may dump the database.
#
# The service is the database's only writer. Callers present a bearer token;
# each token names the actor its writes are attributed to, which of the tags
# that hide a record it sees past, and the most its writes are trusted. A
# record with no such tag is open to every token. The database enforces
# those (row-level security, triggers), and the service applies the schema's
# migrations at startup.
#
# Who gets into the database is decided by CONNECT, revoked from PUBLIC, so a
# new role is a GRANT. pg_hba stays with the deployment: the default local
# peer line is all the service needs.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.brain;
  model = pkgs.callPackage ./model.nix {};
  modelSocket = "/run/brain-embed/model.sock";
  psql = "${config.services.postgresql.package}/bin/psql";

  permissions = {
    actor = {
      kind = lib.mkOption {
        type = lib.types.enum ["person" "agent"];
        description = "Whether a person or an agent writes with the token: the kind of node its writes are attributed to.";
      };
      name = lib.mkOption {
        type = lib.types.str;
        description = "That node's name. brain makes the node when it starts.";
      };
    };
    clearance = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = ''
        The hiding tags (services.brain.hiding) whose records the token
        reads and writes. Every token reads and writes what carries none.
      '';
    };
    trust = lib.mkOption {
      type = lib.types.enum ["external" "agent" "owner"];
      description = ''
        The most the token's writes are trusted: owner for your own token,
        agent for one your agents use. An agent cannot change or delete what
        the owner wrote, tasks excepted.
      '';
    };
  };

  token = lib.types.submodule {
    options =
      permissions
      // {
        file = lib.mkOption {
          type = lib.types.str;
          example = "/var/lib/brain-tokens/me";
          description = ''
            The path, as a string, of a file holding the token: a secret of at
            least 32 characters that you make yourself, different for every
            token. The service reads it as the user brain when it starts, so
            restart brain.service after a change; it cannot read /home. Keep
            the file out of the Nix store, which every user can read.
          '';
        };
        projector = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether this is the note projector's token (edwind's): good for
            POST /v1/projection and nothing else. No other token may project.
          '';
        };
        readOnly = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether the token only reads: good for the GET routes under /v1 and
            nothing else (no writes, no MCP, no CalDAV).
          '';
        };
        tasks = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether the token is for tasks: good for /v1/tasks and /v1/agenda
            and nothing else (no MCP, no CalDAV), and there for a task's own
            fields only (no links, identifiers or other props).
          '';
        };
        notes = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether the token is for notes: it finds and opens nodes and adds
            and changes notes held in brain, with no other writes. It cannot
            also be for tasks, read-only or the projector's.
          '';
        };
        reviews = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether the token is for a review client: good for listing decks,
            a deck's cards, all cards and those due, and for reading and
            adding card reviews, and nothing else (no MCP, no CalDAV).
          '';
        };
        acknowledge = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            Whether the token is only for the owner's buttons on what agents
            finished: closing records read, pages and builds seen or answered
            (POST /v1/catchup/acknowledged and /v1/artifacts/answered), and
            nothing else, no reading included. It needs owner trust.
          '';
        };
      };
  };

  client = lib.types.submodule {
    options =
      permissions
      // {
        scope = lib.mkOption {
          type = lib.types.strMatching "[^[:space:]]+";
          description = "The scope the provider must grant this client for access to brain.";
        };
        users = lib.mkOption {
          type = lib.types.nonEmptyListOf lib.types.nonEmptyStr;
          description = "The usernames accepted for this client, as returned by introspection.";
        };
      };
  };

  configFile = pkgs.writeText "brain.json" (builtins.toJSON (
    {
      listen = {inherit (cfg.listen) address port;};
      inherit (cfg) database;
      migrations = "${cfg.package}/share/brain/migrations";
      inherit (cfg) hiding tokens;
    }
    // lib.optionalAttrs (cfg.oidc != null) {
      oidc = lib.filterAttrs (_: value: value != null) cfg.oidc;
    }
    // lib.optionalAttrs cfg.meaning.enable {
      meaning.socket = modelSocket;
    }
    // lib.optionalAttrs cfg.files.enable {
      files = {inherit (cfg.files) directory fileBytes totalBytes;};
    }
  ));
in {
  options.services.brain = {
    enable = lib.mkEnableOption "brain, the shared memory service";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../package.nix {};
      description = "The brain package.";
    };
    listen = {
      address = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = ''
          The address the service listens on. It speaks plain HTTP, tokens
          included: beyond this host, give it an address in a private network
          (a VPN) or put a reverse proxy with TLS before it. The module opens
          no port in the firewall.
        '';
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = 7676;
        description = "The port the service listens on.";
      };
    };
    database = lib.mkOption {
      type = lib.types.str;
      default = "host=/run/postgresql dbname=brain user=brain";
      description = "libpq connection string of brain's database.";
    };
    hiding = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {};
      example = {prv = "the owner";};
      description = ''
        The tags that hide a record, each with who sees one, in words (told
        to the callers that do). A record carrying such a tag is seen and
        written only by tokens whose clearance lists every such tag on it.
        Tags are otherwise free. brain's code names one: log, which it puts
        on every line of the memory log. Declare it, and clear the tokens
        that may read and write the log for it; without it, the log is
        closed to every token.
      '';
    };
    tokens = lib.mkOption {
      type = lib.types.attrsOf token;
      default = {};
      example = lib.literalExpression ''
        {
          me = {
            file = "/var/lib/brain-tokens/me";
            actor = { kind = "person"; name = "Ada"; };
            trust = "owner";
          };
        }
      '';
      description = "The bearer tokens the service accepts, by label. With none, nobody gets in.";
    };
    oidc = lib.mkOption {
      type = lib.types.nullOr (lib.types.submodule {
        options = {
          introspectionUrl = lib.mkOption {
            type = lib.types.strMatching "https://[^[:space:]]+|http://(127[.]0[.]0[.]1|localhost)(:[0-9]+)?([/?#][^[:space:]]*)?";
            description = "The provider's RFC 7662 endpoint (HTTPS, or loopback HTTP for tests).";
          };
          clients = lib.mkOption {
            type = lib.types.attrsOf client;
            description = "The OAuth clients accepted by brain, keyed by client_id.";
          };
          edgeHeader = lib.mkOption {
            type = lib.types.nullOr lib.types.nonEmptyStr;
            default = null;
            description = "If this header is present, accept provider access tokens only.";
          };
        };
      });
      default = null;
      description = "Accept bearer access tokens from an OpenID provider in addition to static tokens.";
    };
    meaning = {
      enable = lib.mkEnableOption ''
        search by meaning: a small language model on this host
        (brain-embed.service), reached over a Unix socket, that turns the
        records' text into vectors. No text leaves the host. It takes up to
        1.5 GB of memory; Nix downloads the model and compiles its server
        (llama.cpp) on this host, which takes more than 4 GB while it builds.
        Without it, or while it is down, search goes by words'';
      threads = lib.mkOption {
        type = lib.types.ints.positive;
        default = 2;
        description = "How many processor threads the model may use. More make a search hardly faster.";
      };
    };
    files = {
      enable = lib.mkEnableOption ''
        keeping files (photos, sound, anything) in a folder beside the
        database. The folder is not in a dump of the database: have it
        backed up before real files go in'';
      directory = lib.mkOption {
        type = lib.types.strMatching "/var/lib(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+";
        default = "/var/lib/brain-files";
        description = "The folder, below /var/lib. systemd makes it, open to the user brain alone.";
      };
      fileBytes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 200 * 1000 * 1000;
        description = "The largest file brain takes, in bytes.";
      };
      totalBytes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 20 * 1000 * 1000 * 1000;
        description = ''
          How many bytes of files brain takes in all. An upload needs room for
          a file of `fileBytes`, whatever its own size.
        '';
      };
    };
    backupRole = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        A role that may connect and dump the database past its row-level
        security (BYPASSRLS). It must exist already.
      '';
    };
    after = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "Units the service wants and starts after, such as the one bringing up its address.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions =
      [
        {
          assertion = config.services.postgresql.enable -> lib.versionAtLeast config.services.postgresql.package.version "18";
          message = ''
            brain needs PostgreSQL 18 or later, and services.postgresql.package is ${config.services.postgresql.package.version}
            (NixOS chooses it by system.stateVersion). On a host with no database yet, set
            services.postgresql.package = pkgs.postgresql_18; an existing cluster has to be upgraded first
            (NixOS manual, "PostgreSQL", "Upgrading").
          '';
        }
        {
          assertion = cfg.files.enable -> cfg.files.fileBytes <= cfg.files.totalBytes;
          message = "brain files: fileBytes is more than totalBytes, so no file could be taken.";
        }
      ]
      ++ lib.mapAttrsToList (label: token: {
        assertion = lib.count lib.id [token.projector token.readOnly token.tasks token.notes token.reviews token.acknowledge] <= 1;
        message = "brain token ${label}: a token has at most one of projector, readOnly, tasks, notes, reviews and acknowledge.";
      })
      cfg.tokens
      ++ lib.mapAttrsToList (label: token: {
        assertion = token.acknowledge -> token.trust == "owner";
        message = "brain token ${label}: only the owner acknowledges, so a token with acknowledge needs owner trust.";
      })
      cfg.tokens;

    services.postgresql = {
      enable = lib.mkDefault true;
      extensions = ps: [ps.pgvector];
      ensureDatabases = ["brain"];
      ensureUsers = [
        {
          name = "brain";
          ensureDBOwnership = true;
        }
      ];
    };

    systemd.services.brain-postgres-setup = {
      description = "Close brain's database to other roles and create its extensions";
      requires = ["postgresql-setup.service"];
      after = ["postgresql-setup.service"];
      wantedBy = ["multi-user.target"];
      # A synchronous standby must not hold up the setup.
      environment.PGOPTIONS = "-c synchronous_commit=local";
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = "postgres";
        Group = "postgres";
      };
      script = ''
        ${psql} -d brain -X -v ON_ERROR_STOP=1 <<'SQL'
        REVOKE CONNECT, TEMPORARY ON DATABASE brain FROM PUBLIC;
        ${lib.optionalString (cfg.backupRole != null) ''
          GRANT CONNECT ON DATABASE brain TO ${cfg.backupRole};
          ALTER ROLE ${cfg.backupRole} BYPASSRLS;
        ''}CREATE EXTENSION IF NOT EXISTS ltree;
        CREATE EXTENSION IF NOT EXISTS vector;
        CREATE EXTENSION IF NOT EXISTS pg_trgm;
        SQL
      '';
    };

    users.users.brain = {
      isSystemUser = true;
      group = "brain";
    };
    users.groups.brain = {};

    # Its own user, with no network and no way to the database: it reads text
    # it is sent and answers with numbers. brain neither requires it nor
    # waits for it.
    users.users.brain-embed = lib.mkIf cfg.meaning.enable {
      isSystemUser = true;
      group = "brain-embed";
    };
    users.groups.brain-embed = lib.mkIf cfg.meaning.enable {};

    systemd.services.brain-embed = lib.mkIf cfg.meaning.enable {
      description = "The language model of brain's search by meaning";
      wantedBy = ["multi-user.target"];
      # Threads that wait for each other sleep: spinning, on a busy host, took
      # nearly twice the processor time.
      environment.OMP_WAIT_POLICY = "passive";
      serviceConfig = {
        ExecStart = model.command cfg.meaning.threads modelSocket;
        User = "brain-embed";
        Group = "brain-embed";
        Restart = "always";
        RestartSec = 10;
        # brain is in the group, to use the socket.
        RuntimeDirectory = "brain-embed";
        RuntimeDirectoryMode = "0750";
        UMask = "0007";
        MemoryMax = "1500M";
        MemorySwapMax = 0;
        CapabilityBoundingSet = [""];
        InaccessiblePaths = ["-/run/postgresql"];
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        NoNewPrivileges = true;
        PrivateDevices = true;
        PrivateNetwork = true;
        PrivateTmp = true;
        ProtectClock = true;
        ProtectControlGroups = true;
        ProtectHome = true;
        ProtectHostname = true;
        ProtectKernelLogs = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        ProtectProc = "invisible";
        ProtectSystem = "strict";
        RestrictAddressFamilies = ["AF_UNIX"];
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = ["@system-service" "~@privileged"];
      };
    };

    systemd.services.brain = {
      description = "brain, the shared memory service";
      requires = ["brain-postgres-setup.service"];
      wants = cfg.after;
      after = ["brain-postgres-setup.service" "postgresql.service"] ++ cfg.after;
      wantedBy = ["multi-user.target"];
      serviceConfig = {
        ExecStart = "${cfg.package}/bin/brain-server ${configFile}";
        User = "brain";
        Group = "brain";
        SupplementaryGroups = lib.optional cfg.meaning.enable "brain-embed";
        # The one folder it may write to, past ProtectSystem.
        StateDirectory = lib.mkIf cfg.files.enable (lib.removePrefix "/var/lib/" cfg.files.directory);
        StateDirectoryMode = lib.mkIf cfg.files.enable "0700";
        Restart = "always";
        RestartSec = 5;
        UMask = "0077";
        CapabilityBoundingSet = [""];
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        NoNewPrivileges = true;
        PrivateDevices = true;
        PrivateTmp = true;
        ProtectClock = true;
        ProtectControlGroups = true;
        ProtectHome = true;
        ProtectHostname = true;
        ProtectKernelLogs = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        ProtectSystem = "strict";
        RestrictAddressFamilies = ["AF_INET" "AF_INET6" "AF_UNIX"];
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = ["@system-service" "~@privileged"];
      };
    };
  };
}
