{
  description = "MatrixRTC regional LiveKit SFU router";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      perSystem = nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" ];
    in
    {
      packages = perSystem (system:
        let package = nixpkgs.legacyPackages.${system}.python3Packages.callPackage ./package.nix { };
        in { default = package; livekit-sfu-router = package; });

      nixosModules = {
        default = self.nixosModules.livekit-sfu-router;
        livekit-sfu-router = import ./nixos-module.nix;
      };

      devShells = perSystem (system:
        let pkgs = nixpkgs.legacyPackages.${system};
        in { default = pkgs.mkShell { packages = [ pkgs.python312 pkgs.uv ]; }; });

      checks = perSystem (system:
        let pkgs = nixpkgs.legacyPackages.${system};
        in { package = self.packages.${system}.default; }
        // nixpkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          nixos-module = import ./nixos-module-check.nix {
            inherit pkgs;
            inherit (nixpkgs.lib) nixosSystem;
            module = self.nixosModules.default;
          };
        });
    };
}
