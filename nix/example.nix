{
  services.brain = {
    enable = true;
    # The tags that hide a record, each with who sees one, in words.
    hiding = {
      private = "me";
      log = "me and my agents"; # the memory log
    };
    tokens = {
      # You.
      me = {
        file = "/var/lib/brain-tokens/me";
        actor = { kind = "person"; name = "Ada"; };
        trust = "owner";
        clearance = [ "private" "log" ];
      };
      # Every agent on this machine.
      agents = {
        file = "/var/lib/brain-tokens/agents";
        actor = { kind = "agent"; name = "agents"; };
        trust = "agent";
        clearance = [ "log" ];
      };
    };
  };

  programs.brain = {
    enable = true;
    tokenFile = "/var/lib/brain-tokens/agents"; # where BRAIN_AGENT is set
    ownerTokenFile = "/var/lib/brain-tokens/me"; # everywhere else
  };
}
