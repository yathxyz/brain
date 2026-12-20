# brain-anki-publish (../clients/anki): brain's flashcards into an Anki
# collection, through an Anki sync server. Apart from the brain package so
# that Anki is in the closure of the host that publishes, and no other.
{
  anki,
  lib,
  makeWrapper,
  python3,
  stdenvNoCC,
  version,
}:
stdenvNoCC.mkDerivation {
  pname = "brain-anki-publish";
  inherit version;

  src = lib.fileset.toSource {
    root = ../clients/anki;
    fileset = ../clients/anki/brain_anki_publish.py;
  };

  nativeBuildInputs = [makeWrapper];

  installPhase = ''
    runHook preInstall

    install -Dm755 brain_anki_publish.py $out/libexec/brain-anki-publish/brain_anki_publish.py
    makeWrapper ${python3}/bin/python3 $out/bin/brain-anki-publish \
      --set PYTHONNOUSERSITE true \
      --prefix PYTHONPATH : "${anki.lib}/${python3.sitePackages}" \
      --add-flags "$out/libexec/brain-anki-publish/brain_anki_publish.py"

    runHook postInstall
  '';

  meta = {
    description = "Publish brain's flashcards into an Anki collection";
    license = lib.licenses.mit;
    mainProgram = "brain-anki-publish";
    platforms = lib.platforms.linux;
  };
}
