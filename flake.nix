# brain: the package, the Anki publisher, the NixOS modules for the service
# and the command line, the tests, and a shell to run them in.
{
  description = "brain: one graph for notes, tasks, references and agent memory";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = {
    self,
    nixpkgs,
    ...
  }: let
    systems = ["x86_64-linux" "aarch64-linux"];
    each = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
  in {
    packages = each (pkgs: rec {
      default = pkgs.callPackage ./package.nix {};
      brain-anki-publish = pkgs.callPackage ./nix/anki-publish.nix {inherit (default) version;};
      meaning-check = pkgs.callPackage ./nix/meaning-check.nix {};
    });

    nixosModules = {
      server = ./nix/server.nix;
      client = ./nix/client.nix;
      wiki = ./nix/wiki.nix;
    };

    checks = each (pkgs: let
      inherit (pkgs.stdenv.hostPlatform) system;
      # Claude Code is unfree: allowed for the mod's check and nothing else.
      unfree = import nixpkgs {
        inherit system;
        config.allowUnfreePredicate = p: nixpkgs.lib.getName p == "claude-code";
      };
    in
      {
        tests = pkgs.callPackage ./nix/tests.nix {};
        install = pkgs.callPackage ./nix/install-check.nix {};
      }
      // pkgs.callPackages ./nix/client-checks.nix {
        inherit (unfree) claude-code;
        brain = self.packages.${system}.default;
        inherit (self.packages.${system}) brain-anki-publish;
      });

    # Run the tests as a user other than root (initdb refuses root):
    # python -m pytest tests. The clients' tests: README.md.
    devShells = each (pkgs: {
      default = pkgs.mkShell {
        packages = [
          (pkgs.postgresql_18.withPackages (ps: [ps.pgvector]))
          (pkgs.python3.withPackages (ps: [ps.markdown-it-py ps.psycopg ps.pytest ps.tzdata]))
        ];
      };
    });
  };
}
