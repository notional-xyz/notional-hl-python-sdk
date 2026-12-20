{
  description = "Development shell for the Notional HL Python SDK";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      devShells = forAllSystems (
        pkgs:
        let
          # Upper bound of the CI test matrix. nixpkgs no longer ships 3.9 or 3.10.
          python = pkgs.python313;
        in
        {
          default = pkgs.mkShell {
            packages = [
              python
              # The stock poetry runs on nixpkgs' default Python and creates the
              # virtualenv with that interpreter, whatever `python` is on PATH.
              (pkgs.poetry.override { python3 = python; })
              pkgs.gnumake
            ];

            # Same layout as CI: the virtualenv lives in ./.venv, which is gitignored.
            POETRY_VIRTUALENVS_IN_PROJECT = "true";
          };
        }
      );

      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}
