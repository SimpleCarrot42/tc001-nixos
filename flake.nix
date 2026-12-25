{
  description = "TOPDON TC001 (USB 2bdf:0102) thermal camera tools for NixOS";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs:
        let tc001 = pkgs.callPackage ./package.nix { };
        in {
          inherit tc001;
          default = tc001;
        });

      apps = forAll (pkgs:
        let system = pkgs.stdenv.hostPlatform.system;
        in {
          default = {
            type = "app";
            program = "${self.packages.${system}.tc001}/bin/tc001";
          };
        });

      checks = forAll (pkgs:
        let
          python = pkgs.python3.withPackages (ps: [ ps.numpy ps.pillow ps.tkinter ]);
        in {
          tests = pkgs.runCommand "tc001-tests" {
            nativeBuildInputs = [ python ];
          } ''
            cp -r ${./.} source
            chmod -R +w source
            cd source
            python -m unittest discover -s tests -v
            touch $out
          '';
        });

      devShells = forAll (pkgs:
        let python = pkgs.python3.withPackages (ps: [ ps.numpy ps.pillow ps.tkinter ]);
        in {
          default = pkgs.mkShell {
            packages = [ python pkgs.v4l-utils ];
          };
        });

      nixosModules.default = import ./module.nix;
    };
}
