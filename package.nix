{ lib, stdenvNoCC, python3, v4l-utils, makeWrapper }:

let
  python = python3.withPackages (ps: [ ps.numpy ps.pillow ps.tkinter ]);
in
stdenvNoCC.mkDerivation {
  pname = "tc001";
  version = "0.1.0";
  src = ./.;

  nativeBuildInputs = [ makeWrapper ];
  buildInputs = [ python ];

  dontBuild = true;
  dontConfigure = true;

  installPhase = ''
    runHook preInstall
    install -Dm755 src/tc001.py "$out/libexec/tc001/tc001.py"
    makeWrapper "${python}/bin/python3" "$out/bin/tc001" \
      --add-flags "$out/libexec/tc001/tc001.py" \
      --prefix PATH : "${lib.makeBinPath [ v4l-utils ]}"
    install -Dm644 desktop/tc001.desktop "$out/share/applications/tc001.desktop"
    install -Dm644 desktop/tc001.svg "$out/share/icons/hicolor/scalable/apps/tc001.svg"
    runHook postInstall
  '';

  meta = {
    description = "TOPDON TC001 (USB 2bdf:0102) thermal camera viewer and snapshot tool";
    longDescription = ''
      Live viewer, snapshot and health-check commands for the Hik/TM32-based
      TOPDON TC001 (USB 2bdf:0102). Uses only standard UVC video streaming via
      v4l2-ctl; no vendor control commands are sent to the camera.
    '';
    homepage = "https://github.com/SimpleCarrot42/tc001-nixos";
    license = lib.licenses.mit;
    mainProgram = "tc001";
    platforms = lib.platforms.linux;
  };
}
