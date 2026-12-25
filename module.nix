{ config, lib, pkgs, ... }:

let
  cfg = config.programs.tc001;
in
{
  options.programs.tc001 = {
    enable = lib.mkEnableOption "TOPDON TC001 thermal camera viewer and tools";

    users = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "alice" ];
      description = ''
        Existing users to add to the video group, so the camera can also be
        opened from SSH/headless sessions where logind's active-seat ACL does
        not apply.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ (pkgs.callPackage ./package.nix { }) ];
    users.users = lib.genAttrs cfg.users (name: {
      extraGroups = [ "video" ];
    });
  };
}
