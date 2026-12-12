# brain: the package, the NixOS modules for the service and the command
# line, the tests, and a shell to run them in.
{
  description = "brain: one graph for notes, tasks, references and agent memory";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = {nixpkgs, ...}: let
    systems = ["x86_64-linux" "aarch64-linux"];
    each = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
  in {
    packages = each (pkgs: {default = pkgs.callPackage ./package.nix {};});

    nixosModules = {
      server = ./nix/server.nix;
      client = ./nix/client.nix;
    };

    checks = each (pkgs: {tests = pkgs.callPackage ./nix/tests.nix {};});

    # Run the tests as a user other than root (initdb refuses root):
    # python -m pytest tests
    devShells = each (pkgs: {
      default = pkgs.mkShell {
        packages = [
          (pkgs.postgresql_18.withPackages (ps: [ps.pgvector]))
          (pkgs.python3.withPackages (ps: [ps.psycopg ps.pytest ps.tzdata]))
        ];
      };
    });
  };
}
