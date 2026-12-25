# README.md followed word for word on a fresh NixOS machine: its brain.nix
# (example.nix) and every shell block from Install to Backup and restore, run
# by an ordinary user. The machine has no internet, so two blocks are left
# out: the rebuild, done here by the test, and Claude Code's.
{
  lib,
  testers,
}: let
  readme = ../README.md;
  indented = lib.concatMapStringsSep "\n" (line: lib.optionalString (line != "") "   ${line}") (lib.splitString "\n" (lib.removeSuffix "\n" (lib.readFile ./example.nix)));
in
  assert lib.assertMsg (lib.hasInfix indented (lib.readFile readme)) "README.md: the brain.nix of Install is not nix/example.nix";
    testers.runNixOSTest {
      name = "brain-install";
      nodes.machine = {
        imports = [./server.nix ./client.nix ./example.nix];
        users.users.ada = {
          isNormalUser = true;
          extraGroups = ["wheel"];
        };
        security.sudo.wheelNeedsPassword = false;
      };
      testScript = ''
        import re
        import shlex

        text = open("${readme}").read()
        text = text[text.index("\n## Install\n"):text.index("\n## Layout\n")]
        blocks = [re.sub(r"(?m)^ {3}", "", b) if b.startswith("   ") else b for b in re.findall(r"```sh\n(.*?)\n *```", text, re.S)]
        blocks = [b for b in blocks if "nixos-rebuild" not in b and "claude mcp" not in b]

        def ada(script):
            out = machine.succeed("su - ada -c " + shlex.quote("set -e\n" + script) + " 2>&1")
            print(out)
            return out

        machine.wait_for_unit("multi-user.target")
        said = []
        for block in blocks:
            said.append(ada(block))
            if "systemctl" in block:
                machine.wait_for_open_port(7676)
        everything = "\n".join(said)
        assert "agents (token agents): trust agent" in everything, everything
        assert "Ada (token me): trust owner" in everything, everything
        assert "the owner, because BRAIN_AGENT is not set" in everything and "an agent, because BRAIN_AGENT is set" in everything
        assert everything.count("What the pump cost") == 2, "once when added, once for its owner, never for the agents"
        # After the restore, as before it.
        assert "Pump house: the valve order" in ada("brain search valve")
        assert "What the pump cost" in ada("brain search tag:private")
        ada("brain zoom | grep squeaks")
        # The database is closed to other roles again.
        grants = machine.succeed("sudo -u postgres psql -Atc \"select datacl from pg_database where datname = 'brain'\"")
        assert grants.strip() == "{brain=CTc/brain}", grants
      '';
    }
