# Search quality with the real model (../tests/meaning/measure.py), on
# llama-server as the service runs it. Outside `nix flake check`, as it
# fetches the model: nix build .#meaning-check -L
{
  lib,
  callPackage,
  runCommand,
  postgresql_18,
  python3,
}: let
  src = lib.fileset.toSource {
    root = ./..;
    fileset = lib.fileset.unions [../src ../tests];
  };
in
  runCommand "brain-meaning-check" {
    nativeBuildInputs = [
      (postgresql_18.withPackages (ps: [ps.pgvector]))
      (python3.withPackages (ps: [ps.psycopg ps.pytest ps.tzdata]))
    ];
  } ''
    export OMP_WAIT_POLICY=passive HOME=$TMPDIR PYTHONDONTWRITEBYTECODE=1 BRAIN_MODEL_SOCKET=$PWD/model.sock
    ${(callPackage ./model.nix {}).command 2 "model.sock"} &
    python -m pytest -sq -p no:cacheprovider --rootdir=${src} ${src}/tests/meaning/measure.py | tee $out
    grep VmHWM /proc/$!/status | tee -a $out
  ''
