{ config, lib, pkgs, ... }:

let
  inherit (lib) mkEnableOption mkIf mkOption types;
  cfg = config.services.livekit-sfu-router;
  credentials = "/run/credentials/livekit-sfu-router.service";
  credentialName = r: "livekit-keys-${r.name}";
  option = type: default: description: mkOption { inherit type default description; };
  configFile = pkgs.writeText "livekit-sfu-router.json" (builtins.toJSON {
    listen_host = cfg.listenHost;
    listen_port = cfg.listenPort;
    status_listen_host = cfg.statusListenHost;
    status_listen_port = cfg.statusListenPort;
    geoip_db_path = if cfg.geoipDbPath == null then "" else "${cfg.geoipDbPath}";
    probe_interval = cfg.probeIntervalSeconds;
    probe_timeout = cfg.probeTimeoutSeconds;
    upstream_timeout = cfg.upstreamTimeoutSeconds;
    room_cache_ttl = cfg.roomCacheTtlSeconds;
    fail_threshold = cfg.failThreshold;
    room_alias_format = cfg.roomAliasFormat;
    regions = map (r: {
      inherit (r) name lat lon default;
      jwt_url = r.jwtUrl;
      livekit_http_url = r.livekitHttpUrl;
      key_file = "${credentials}/${credentialName r}";
      max_participants = r.maxParticipants;
      media_tcp_host = r.mediaTcpHost;
      media_tcp_port = r.mediaTcpPort;
    }) cfg.regions;
  });
in
{
  options.services.livekit-sfu-router = {
    enable = mkEnableOption "the MatrixRTC regional LiveKit SFU router";
    package = mkOption {
      type = types.package;
      default = pkgs.python3Packages.callPackage ./package.nix { };
      defaultText = lib.literalExpression "pkgs.python3Packages.callPackage ./package.nix { }";
      description = "LiveKit SFU router package to run.";
    };
    listenHost = option types.str "127.0.0.1" "Public API bind address.";
    listenPort = option types.port 8090 "Public API port.";
    statusListenHost = option types.str "127.0.0.1" "Private status bind address (loopback IP).";
    statusListenPort = option types.port 8093 "Private status port.";
    geoipDbPath = mkOption {
      type = types.nullOr (types.either types.path types.str);
      default = "${pkgs.dbip-city-lite}/share/dbip/dbip-city-lite.mmdb";
      defaultText = lib.literalExpression "\"\${pkgs.dbip-city-lite}/share/dbip/dbip-city-lite.mmdb\"";
      description = "City-level MMDB file, or null to disable geographic routing.";
    };
    probeIntervalSeconds = option types.number 5.0 "Time between probe rounds, in seconds.";
    probeTimeoutSeconds = option types.number 3.0 "Timeout for each health probe, in seconds.";
    upstreamTimeoutSeconds = option types.number 10.0 "Token issuer request timeout, in seconds (zero disables it).";
    roomCacheTtlSeconds = option types.number 30.0 "Initial room placement pin duration, in seconds.";
    failThreshold = option types.ints.positive 2 "Consecutive ListRooms or media TCP failures before marking that probe unhealthy.";
    roomAliasFormat = option (types.enum [ "legacy" "element-v0.11" ]) "legacy" "Room alias format shared by all regional token issuers.";
    memoryMax = option types.str "256M" "Systemd memory limit for the router service.";
    logLevel = option (types.enum [ "CRITICAL" "ERROR" "WARNING" "INFO" "DEBUG" ]) "INFO" "Python logging level.";
    after = option (types.listOf types.str) [ ] "Additional systemd ordering dependencies.";
    extraRestartTriggers = option (types.listOf types.anything) [ ] "Extra restart triggers, such as encrypted credential source files.";
    regions = option (types.listOf (types.submodule {
      options = {
        name = mkOption { type = types.str; description = "Unique region identifier."; };
        jwtUrl = mkOption { type = types.str; description = "Base URL of the MatrixRTC JWT issuer."; };
        livekitHttpUrl = mkOption { type = types.str; description = "LiveKit HTTP API base URL."; };
        keyFile = mkOption {
          type = types.pathWith { inStore = false; absolute = true; };
          description = "Absolute runtime key file path outside the Nix store, given as a string.";
        };
        lat = mkOption { type = types.number; description = "Region latitude."; };
        lon = mkOption { type = types.number; description = "Region longitude."; };
        maxParticipants = mkOption { type = types.ints.unsigned; description = "Soft participant limit for new rooms."; };
        default = option types.bool false "Whether this is the default region.";
        mediaTcpHost = option (types.nullOr types.str) null "Media TCP probe host.";
        mediaTcpPort = option (types.nullOr (types.ints.between 1 65535)) null "Media TCP probe port.";
      };
    })) [ ] "Regional SFUs and their token issuers.";
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.regions != [ ];
        message = "services.livekit-sfu-router: regions must not be empty";
      }
      {
        assertion = lib.all (r: builtins.match "^[A-Za-z0-9._-]+$" r.name != null) cfg.regions;
        message = "services.livekit-sfu-router: region names must match ^[A-Za-z0-9._-]+$";
      }
      {
        assertion = lib.length (lib.unique (map (r: r.name) cfg.regions)) == lib.length cfg.regions;
        message = "services.livekit-sfu-router: region names must be unique";
      }
      {
        assertion = lib.count (r: r.default) cfg.regions == 1;
        message = "services.livekit-sfu-router: exactly one region must be the default";
      }
      {
        assertion = lib.all (r: (r.mediaTcpHost == null) == (r.mediaTcpPort == null)) cfg.regions;
        message = "services.livekit-sfu-router: mediaTcpHost and mediaTcpPort must be set together";
      }
      {
        assertion = cfg.statusListenHost == "::1"
          || builtins.match "^127([.](0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])){3}$" cfg.statusListenHost != null;
        message = "services.livekit-sfu-router: statusListenHost must be a loopback IP address";
      }
    ];

    systemd.services.livekit-sfu-router = {
      description = "MatrixRTC regional LiveKit SFU router";
      restartTriggers = [ configFile cfg.package ] ++ cfg.extraRestartTriggers;
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ] ++ cfg.after;
      serviceConfig = {
        ExecStart = "${lib.getExe cfg.package} --config ${configFile} --log-level ${lib.escapeShellArg cfg.logLevel}";
        LoadCredential = map (r: "${credentialName r}:${r.keyFile}") cfg.regions;
        DynamicUser = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        NoNewPrivileges = true;
        LockPersonality = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        MemoryMax = cfg.memoryMax;
        TasksMax = 64;
        Restart = "on-failure";
        RestartSec = 5;
        UMask = "077";
      };
    };
  };
}
