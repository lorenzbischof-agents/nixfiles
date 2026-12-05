{
  config,
  lib,
  pkgs,
  ...
}:
let
  port = 3774;
  uid = 1002;
  t3code = pkgs.llm-agents.t3code.override { providerPackages = [ ]; };
  address = lib.head config.services.nginx.defaultListenAddresses;
in
{
  users.users.jane = {
    inherit uid;
    isNormalUser = true;
    description = "Jane personal assistant";
    homeMode = "0700";
    linger = true;
    openssh.authorizedKeys.keys = config.users.users.lbischof.openssh.authorizedKeys.keys;
    packages = [ t3code ];
  };

  # The shared agent wrappers resolve Basic Memory paths inside each user's
  # home. Jane owns her instructions and provider logins;
  # keep those writable rather than linking them into the Nix store.

  systemd.user.services.t3code-jane = {
    description = "Jane's T3 Code server";
    wantedBy = [ "default.target" ];
    unitConfig.ConditionUser = "jane";
    restartIfChanged = false;
    path = [
      "/run/wrappers"
      "/etc/profiles/per-user/jane"
      "/run/current-system/sw"
    ];
    serviceConfig = {
      ExecStart = "${lib.getExe t3code} serve --host ${address} --port ${toString port}";
      Restart = "always";
      RestartSec = "5s";
      UMask = "0077";
      # Serve prints pairing details at startup. Mint them explicitly with
      # `t3 pair` instead of retaining them in the journal.
      StandardOutput = "null";
      # The agent account can read the system journal, but not Jane's home.
      StandardError = "append:%h/.t3-errors.log";
    };
  };

  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ port ];
  my.homelab.ports = [ port ];

  my.services.galaxus-mcp.users = [ "jane" ];
  my.services.cooklang-mcp.users = [ "jane" ];

  # Neither assistant may impersonate the other's server during a restart.
  # Slice-wide bind restrictions also cover shells and transient agent units.
  systemd.slices."user-${toString config.users.users.agent.uid}".sliceConfig.SocketBindDeny = [
    "tcp:${toString port}"
  ];
  systemd.slices."user-${toString uid}" = {
    overrideStrategy = "asDropin";
    sliceConfig = {
      SocketBindDeny = [ "tcp:3773" ];
      MemoryHigh = "3G";
      MemoryMax = "4G";
      TasksMax = 4096;
      CPUWeight = 20;
      IOWeight = 20;
    };
  };

  # Fixed-output builds share the host network outside the users' slices.
  systemd.services.nix-daemon.serviceConfig.SocketBindDeny = [
    "tcp:3773"
    "tcp:${toString port}"
  ];
}
