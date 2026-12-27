# brain: the service (brain-server, run by nix/server.nix, with its CalDAV
# face), its command line (brain, standard library only, for any host, with
# the session and task importers), the modules both share (text rendering,
# secret patterns, the search language, task rules, iCalendar, Org), the guide the command line
# prints, the database migrations the service applies, and two harness clients
# as files to load: the Claude Code mod (share/brain/claude-code) and the omp
# extension (share/brain/omp/brain.ts). brain-wiki shows the records as web
# pages (docs/wiki.md).
{
  lib,
  stdenvNoCC,
  python3,
}: let
  serverPython = python3.withPackages (ps: [ps.psycopg ps.tzdata]);
  wikiPython = python3.withPackages (ps: [ps.markdown-it-py ps.tzdata]);
  # -I keeps the environment and the script's directory off sys.path, so the
  # modules are found only where they were installed.
  launcher = python: module: ''
    #!${python}/bin/python3 -I
    import sys
    sys.path.insert(0, "${placeholder "out"}/lib/brain")
    import ${module}
    ${module}.main()
  '';
  clients = lib.fileset.toSource {
    root = ./clients;
    fileset = lib.fileset.unions [./clients/claude-code ./clients/omp/brain.ts];
  };
in
  stdenvNoCC.mkDerivation {
    pname = "brain";
    version = "0.29.0";

    src = lib.fileset.toSource {
      root = ./src;
      fileset = lib.fileset.unions [
        ./src/brain_server.py
        ./src/brain_cli.py
        ./src/brain_login.py
        ./src/brain_signin.py
        ./src/brain_files.py
        ./src/brain_artifacts.py
        ./src/brain_format.py
        ./src/brain_gate.py
        ./src/brain_location.py
        ./src/brain_page.py
        ./src/brain_import.py
        ./src/brain_nodes_import.py
        ./src/brain_bib.py
        ./src/brain_zotero.py
        ./src/brain_secrets.py
        ./src/brain_meaning.py
        ./src/brain_query.py
        ./src/brain_schedule.py
        ./src/brain_tasks.py
        ./src/brain_ical.py
        ./src/brain_org.py
        ./src/brain_task_import.py
        ./src/brain_caldav.py
        ./src/brain_wiki.py
        ./src/wiki.css
        ./src/guide.md
        ./src/migrations
      ];
    };

    dontBuild = true;

    installPhase = ''
      runHook preInstall
      mkdir -p $out/bin $out/lib/brain $out/share/brain
      cp brain_cli.py brain_login.py brain_signin.py brain_server.py brain_artifacts.py brain_files.py brain_format.py brain_gate.py brain_import.py brain_nodes_import.py brain_bib.py brain_zotero.py brain_secrets.py brain_meaning.py brain_query.py brain_schedule.py \
        brain_location.py brain_page.py brain_tasks.py brain_ical.py brain_org.py brain_task_import.py brain_caldav.py brain_wiki.py wiki.css $out/lib/brain/
      for module in brain_cli brain_server; do
        substituteInPlace "$out/lib/brain/$module.py" --replace-fail '"unpackaged"' "\"$version\""
      done
      cat > $out/bin/brain <<'PY'
      ${launcher python3 "brain_cli"}
      PY
      cat > $out/bin/brain-server <<'PY'
      ${launcher serverPython "brain_server"}
      PY
      cat > $out/bin/brain-wiki <<'PY'
      ${launcher wikiPython "brain_wiki"}
      PY
      chmod 0755 $out/bin/brain $out/bin/brain-server $out/bin/brain-wiki
      cp guide.md $out/share/brain/guide.md
      cp -r migrations $out/share/brain/migrations
      cp -r ${clients}/claude-code $out/share/brain/claude-code
      install -Dm644 ${clients}/omp/brain.ts $out/share/brain/omp/brain.ts
      runHook postInstall
    '';

    meta = {
      description = "Shared memory graph for people and agents";
      mainProgram = "brain";
      platforms = lib.platforms.unix;
    };
  }
