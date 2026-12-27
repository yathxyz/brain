# brain's tests (../tests) against a throwaway PostgreSQL in the build
# sandbox: the service, its CalDAV face, the command line and the task
# importer, with the database's own row-level security and triggers.
{
  lib,
  callPackage,
  runCommand,
  postgresql_18,
  python3,
  anki,
  gitMinimal,
}: let
  brain = callPackage ../package.nix {};
  postgresql = postgresql_18.withPackages (ps: [ps.pgvector]);
  python = python3.withPackages (ps: [ps.markdown-it-py ps.psycopg ps.pytest ps.tzdata]);
  src = lib.fileset.toSource {
    root = ./..;
    fileset = lib.fileset.unions [../src ../tests ../clients/anki ../docs/schema.md];
  };
in
  runCommand "brain-tests" {
    nativeBuildInputs = [postgresql python gitMinimal];
  } ''
    # Check the installed launcher offline, before starting the test service.
    env -i ${brain}/bin/brain --version >version.out 2>version.err
    diff -u <(echo "brain ${brain.version}") version.out
    diff -u /dev/null version.err
    export HOME=$TMPDIR PYTHONDONTWRITEBYTECODE=1
    # Anki's library, for the way from brain to a collection.
    export PYTHONPATH=${anki.lib}/${python3.sitePackages}
    python -m pytest -q -p no:cacheprovider ${src}/tests
    touch $out
  ''
