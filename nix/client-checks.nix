# The tests of ../clients, one check each: the Claude Code mod as the brain
# package ships it, against Claude Code (its validation, then its own tests;
# the mod API changes between releases, so an older Claude Code may fail
# them), the omp extension against a fake omp, and the Anki publisher against
# a fake change feed and a throwaway collection. None reaches a brain service.
{
  anki,
  brain,
  brain-anki-publish,
  claude-code,
  nodejs,
  python3,
  runCommand,
}: let
  clients = ../clients;
in {
  claude-code-mod = runCommand "brain-claude-code-mod-tests" {nativeBuildInputs = [claude-code];} ''
    set -o pipefail
    export HOME=$TMPDIR/home
    mkdir -p "$HOME"
    cp -r ${brain}/share/brain/claude-code claude-code
    chmod -R u+w claude-code
    # validate reports a type error as a warning and still exits 0.
    claude plugin validate claude-code 2>&1 | tee validate.out
    if grep -q 'error TS' validate.out; then exit 1; fi
    claude plugin test claude-code
    touch $out
  '';

  omp-extension = runCommand "brain-omp-extension-tests" {nativeBuildInputs = [nodejs];} ''
    export HOME=$TMPDIR
    node --experimental-strip-types --test ${clients}/omp/brain.test.ts
    touch $out
  '';

  anki-publish = runCommand "brain-anki-publish-tests" {
    nativeBuildInputs = [(python3.withPackages (ps: [ps.pytest]))];
  } ''
    export HOME=$TMPDIR PYTHONDONTWRITEBYTECODE=1
    # The installed command finds Anki's library.
    ${brain-anki-publish}/bin/brain-anki-publish --help >/dev/null
    PYTHONPATH=${anki.lib}/${python3.sitePackages} python -m pytest -q -p no:cacheprovider ${clients}/anki
    touch $out
  '';
}
