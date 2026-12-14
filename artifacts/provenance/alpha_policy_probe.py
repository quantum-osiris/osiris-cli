from osiris_cli.exec_policy import CommandRequest, classify

for argv in (("cat", "hello.txt"), ("pytest", "-q"), ("git", "status"),
             ("python3", "-m", "pytest", "-q")):
    decision = classify(CommandRequest(argv=argv, cwd=".", origin="human", root="."))
    print(argv, decision.tier, decision.decision, list(decision.reasons))
