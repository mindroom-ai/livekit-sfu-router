{ pkgs, nixosSystem, module }:

let
  inherit (pkgs) lib;
  eu = {
    name = "eu";
    jwtUrl = "http://127.0.0.1:8091";
    livekitHttpUrl = "https://eu.example.org";
    keyFile = "/run/agenix/livekit-eu";
    lat = 49.4521;
    lon = 11.0767;
    maxParticipants = 200;
    default = true;
  };
  us = eu // {
    name = "us";
    jwtUrl = "http://127.0.0.1:8092";
    livekitHttpUrl = "https://us.example.org";
    keyFile = "/run/agenix/livekit-us";
    lat = 47.6740;
    lon = -122.1215;
    maxParticipants = 30;
    default = false;
    mediaTcpHost = "us.example.org";
    mediaTcpPort = 7881;
  };
  eval = options: (nixosSystem {
    modules = [
      module
      {
        nixpkgs.pkgs = pkgs;
        system.stateVersion = "26.05";
      }
      { services.livekit-sfu-router = options; }
    ];
  }).config;
  options = {
    enable = true;
    regions = [ eu us ];
    after = [ "lk-jwt-service.service" ];
    extraRestartTriggers = [ "example-trigger" ];
    geoipDbPath = null;
    statusListenHost = "::1";
  };
  enabled = eval options;
  unit = enabled.systemd.services.livekit-sfu-router;
  configFile = lib.head unit.restartTriggers;
  # Only path handling is under test here; the fixture need not be a real MMDB.
  geoipPath = ./LICENSE;
  withGeoip = eval (options // { geoipDbPath = geoipPath; });
  geoipConfigFile = lib.head withGeoip.systemd.services.livekit-sfu-router.restartTriggers;
  withElement = eval (options // { roomAliasFormat = "element-v0.11"; });
  elementConfigFile = lib.head withElement.systemd.services.livekit-sfu-router.restartTriggers;
  failed = config: map (a: lib.removePrefix prefix a.message) (lib.filter
    (a: !a.assertion && lib.hasPrefix prefix a.message) config.assertions);
  prefix = "services.livekit-sfu-router: ";
  rejects = overrides: reason: lib.elem reason (failed (eval (options // overrides)));
  acceptsKeyFile = keyFile: (builtins.tryEval (lib.head (eval (options // {
    regions = [ (eu // { inherit keyFile; }) us ];
  })).services.livekit-sfu-router.regions).keyFile).success;
  python = pkgs.python3.withPackages (ps: [ (ps.toPythonModule enabled.services.livekit-sfu-router.package) ]);
in
assert !(eval { }).systemd.services ? livekit-sfu-router;
assert failed (eval { }) == [ ];
assert failed enabled == [ ];
assert builtins.getContext geoipConfigFile.text == builtins.getContext "${geoipPath}";
assert unit.serviceConfig.LoadCredential == [ "livekit-keys-eu:/run/agenix/livekit-eu" "livekit-keys-us:/run/agenix/livekit-us" ];
assert unit.serviceConfig.MemoryMax == "256M";
assert (eval (options // { memoryMax = "384M"; })).systemd.services.livekit-sfu-router.serviceConfig.MemoryMax == "384M";
assert unit.serviceConfig.TasksMax == 64;
assert !(acceptsKeyFile geoipPath);
assert !(acceptsKeyFile "${geoipPath}");
assert !(acceptsKeyFile "keys/eu");
assert unit.serviceConfig.ExecStart == "${lib.getExe enabled.services.livekit-sfu-router.package} --config ${configFile} --log-level ${lib.escapeShellArg "INFO"}";
assert unit.after == [ "network-online.target" "lk-jwt-service.service" ];
assert lib.last unit.restartTriggers == "example-trigger";
assert failed (eval (options // { statusListenHost = "127.0.0.2"; })) == [ ];
assert rejects { regions = [ ]; } "regions must not be empty";
assert rejects { regions = [ eu (us // { name = "eu"; }) ]; } "region names must be unique";
assert rejects { regions = [ (eu // { name = "a:b"; }) us ]; } "region names must match ^[A-Za-z0-9._-]+$";
assert rejects { regions = [ us ]; } "exactly one region must be the default";
assert rejects { regions = [ eu (us // { default = true; }) ]; } "exactly one region must be the default";
assert rejects { regions = [ eu (us // { mediaTcpPort = null; }) ]; } "mediaTcpHost and mediaTcpPort must be set together";
assert rejects { regions = [ eu (us // { mediaTcpHost = null; }) ]; } "mediaTcpHost and mediaTcpPort must be set together";
assert rejects { statusListenHost = "0.0.0.0"; } "statusListenHost must be a loopback IP address";
assert rejects { statusListenHost = "127.0.0.256"; } "statusListenHost must be a loopback IP address";
pkgs.runCommand "livekit-sfu-router-nixos-module-check" { } ''
  ${python}/bin/python - <<'PY'
  from livekit_sfu_router import Config

  config = Config.from_file("${configFile}")
  assert config.status_listen_host == "::1" and config.geoip_db_path == ""
  assert config.room_alias_format == "legacy"
  assert Config.from_file("${elementConfigFile}").room_alias_format == "element-v0.11"
  assert Config.from_file("${geoipConfigFile}").geoip_db_path == "${geoipPath}"
  eu, us = config.regions
  assert eu.name == "eu" and eu.default and eu.media_tcp_host is None
  assert us.name == "us" and not us.default and us.media_tcp_port == 7881
  for region in config.regions:
      assert region.key_file == f"/run/credentials/livekit-sfu-router.service/livekit-keys-{region.name}"
  PY
  touch "$out"
''
