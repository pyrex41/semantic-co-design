{
  description = "Specialize executable Shen and Maude behavior specifications to native code";

  inputs.capcov.url = "github:pyrex41/capcov/23f7841ca7369bf793c633e682fb00c77afc644c";
  inputs.nixpkgs.follows = "capcov/nixpkgs";

  outputs = { self, nixpkgs, capcov }:
    let
      eachSystem = nixpkgs.lib.genAttrs [ "aarch64-darwin" "aarch64-linux" "x86_64-linux" ];
      environment = system:
        let pkgs = nixpkgs.legacyPackages.${system};
            shenJit = pkgs.callPackage ./nix/shen-jit.nix { };
            hegel = pkgs.python3Packages.callPackage ./nix/hegel.nix { };
        in {
          nativeBuildInputs = [ pkgs.clang (pkgs.python3.withPackages (p: [ p.wasmtime hegel ])) pkgs.maude shenJit pkgs.lld ];
          buildInputs = [ pkgs.sqlite ];
          SHEN_JIT = "${shenJit}/bin/shen-jit";
          # The wrapped compiler targets the host; wasm32 needs the bare driver and wasm-ld.
          WASM_CLANG = "${pkgs.llvmPackages.clang-unwrapped}/bin/clang";
          PYTHONDONTWRITEBYTECODE = "1";
        };
      # experiments/unkernel_probe: Linux as a wasm module under Node, both pinned.
      unkernel = system: let pkgs = nixpkgs.legacyPackages.${system}; in {
        nativeBuildInputs = [ pkgs.nodejs_24 pkgs.python3 ];
        UNKERNEL = "${self.packages.${system}.unkernel}";
      };
      # experiments/unkernel_probe/guest_node_*: the tool's environment, Node with the pinned unkernel, and zig.
      ukNode = system: let env = environment system; pkgs = nixpkgs.legacyPackages.${system}; in env // {
        nativeBuildInputs = env.nativeBuildInputs ++ [ pkgs.nodejs_24 ];
        inherit (unkernel system) UNKERNEL;
        ZIG = "${pkgs.zig}/bin/zig";
      };
      # nix/node.nix: the node runtime, the conformance command and one package per example.
      packed = system: import ./nix/node.nix {
        pkgs = nixpkgs.legacyPackages.${system};
        src = self;
        environment = environment system;
      };
    in {
      packages = eachSystem (system: let
        pkgs = nixpkgs.legacyPackages.${system};
        env = environment system;
        hegel = pkgs.python3Packages.callPackage ./nix/hegel.nix { };
        python = pkgs.python3.withPackages (p: [ p.wasmtime hegel ]);
        p = packed system;
      in {
        scd = pkgs.writeShellScriptBin "scd" ''
          export PATH="${pkgs.lib.makeBinPath env.nativeBuildInputs}''${PATH:+:$PATH}"
          export PYTHONPATH="${self}''${PYTHONPATH:+:$PYTHONPATH}"
          export SHEN_JIT="${env.SHEN_JIT}"
          export WASM_CLANG="${env.WASM_CLANG}"
          export PYTHONDONTWRITEBYTECODE=1
          exec ${python}/bin/python3 -m scd "$@"
        '';
        node-runtime = p.runtime;
        node-conform = p.conform;
        accepted_job = p.node { example = "accepted_job"; };
        accepted_job-reply-before-ack = p.node { example = "accepted_job"; mutant = "reply-before-ack"; };
        heartbeat = p.node { example = "heartbeat"; nodes = 2; };
        unkernel = pkgs.callPackage ./nix/unkernel.nix { };
      } // import ./tool/solo5/nix { inherit pkgs; });
      nixosModules.default = ./nix/module.nix;
      devShells = eachSystem (system: {
        # Everything a check below is run with: the tool's environment, and Node with the pinned unkernel.
        default = let env = environment system; in nixpkgs.legacyPackages.${system}.mkShell (env // {
          nativeBuildInputs = env.nativeBuildInputs ++ [ nixpkgs.legacyPackages.${system}.nodejs_24 ];
          inherit (unkernel system) UNKERNEL;
        });
        research = let env = environment system; in nixpkgs.legacyPackages.${system}.mkShell (env // {
          nativeBuildInputs = env.nativeBuildInputs ++ [ capcov.packages.${system}.bifrost nixpkgs.legacyPackages.${system}.git ];
          PYTHONPATH = "${capcov}/src";
          BIFROST_SHEN_GO = "${capcov.packages.${system}.shen-go}/bin/shen";
        });
        # The probe's own inputs and nothing else; default has them too.
        unkernel = nixpkgs.legacyPackages.${system}.mkShell (unkernel system);
        # experiments/unkernel_probe/guest_node_*: default plus zig, the cross compiler that builds
        # the node as a static aarch64-linux program on any host (no Linux builder needed).
        uk-node = nixpkgs.legacyPackages.${system}.mkShell (ukNode system);
      });
      checks = eachSystem (system: {
        generated-applications = let
          pkgs = nixpkgs.legacyPackages.${system};
          python = pkgs.python3.withPackages (p: [ p.cython ]);
          shen = pkgs.callPackage ./nix/shen-jit.nix { };
        in pkgs.runCommand "generated-applications" {
          nativeBuildInputs = [ python pkgs.clang shen ];
          PYTHONDONTWRITEBYTECODE = "1";
          SHEN_JIT = "${shen}/bin/shen-jit";
        } ''
          cd ${self}
          python3 example/qualify.py
          touch "$out"
        '';
        book-projections = nixpkgs.legacyPackages.${system}.runCommand "book-projections" (environment system) ''
          cd ${self}
          python3 -m experiments.patterns.projections.check
          python3 -m experiments.patterns.projections.check_core
          python3 -m experiments.patterns.projections.check_catalog
          python3 -m experiments.patterns.projections.check_library
          touch "$out"
        '';
        staged-examples = nixpkgs.legacyPackages.${system}.runCommand "staged-examples" (environment system) ''
          cd ${self}
          python3 -m unittest specializer.test_backend
          python3 -m specializer.check_backend_contract
          python3 -m experiments.patterns
          python3 -m examples.check_artifacts
          for example in vm decoder railway query; do
            python3 -m examples."$example".check
          done
          python3 -m experiments.branching_vm.check
          touch "$out"
        '';
        sim-tool = nixpkgs.legacyPackages.${system}.runCommand "sim-tool" (environment system) ''
          cd ${self}
          python3 -m tool check kernel sim gossip
          touch "$out"
        '';
        # A gate of its own rather than one more name on the line above: the check takes
        # about six minutes, and other targets are being added next to it.
        workflow = nixpkgs.legacyPackages.${system}.runCommand "workflow" (environment system) ''
          cd ${self}
          python3 -m tool check workflow
          touch "$out"
        '';
        # The effect shim of tool/solo5 as a host process, against the simulator. The
        # unikernels themselves need Linux and a tap device: see tool/solo5/README.md.
        solo5-host = nixpkgs.legacyPackages.${system}.runCommand "solo5-host" (environment system) ''
          cd ${self}
          python3 -m tool check solo5-host
          touch "$out"
        '';
        # Three Raft servers on that shim, as three host processes with the harness as the
        # network between them: tool/solo5/README.md, "A cluster". Timers run on the
        # machine's clock, so this gate depends on the machine not being starved.
        solo5-cluster-host = nixpkgs.legacyPackages.${system}.runCommand "solo5-cluster-host" (environment system) ''
          cd ${self}
          python3 -m tool check solo5-cluster-host
          touch "$out"
        '';
        # The Raft target, as two checks so that each stays under ten minutes. TLC on the
        # published raft.tla is not one of them: see targets/raft/README.md, section 10.
        raft = nixpkgs.legacyPackages.${system}.runCommand "raft" (environment system) ''
          cd ${self}
          python3 -m tool check raft
          touch "$out"
        '';
        raft-mutants = nixpkgs.legacyPackages.${system}.runCommand "raft-mutants" (environment system) ''
          cd ${self}
          python3 -m targets.raft.check mutants
          touch "$out"
        '';
        # One check per rung of WASM.md. Rung 1: the wasm step under the simulator.
        wasm-step = nixpkgs.legacyPackages.${system}.runCommand "wasm-step" (environment system) ''
          cd ${self}
          export HOME=$TMPDIR
          NODE_TARGET=wasm python3 -m tool check kernel accepted_job
          touch "$out"
        '';
        # Rung 2: schedules generated and shrunk by Hegel, on the host target (wasm-step runs them on the module).
        hegel-step = nixpkgs.legacyPackages.${system}.runCommand "hegel-step" (environment system) ''
          cd ${self}
          export HOME=$TMPDIR
          python3 -c 'import hegel; print("hegeltest", hegel.__version__, "libhegel", hegel.engine_version())'
          python3 -m tool check accepted_job
          touch "$out"
        '';
        # Rung 3: real processes on loopback, killed and restarted; needs no network beyond localhost.
        real-host = nixpkgs.legacyPackages.${system}.runCommand "real-host"
          (environment system // { __darwinAllowLocalNetworking = true; }) ''
          cd ${self}
          export HOME=$TMPDIR
          python3 -m tool real heartbeat accepted_job
          touch "$out"
        '';
        # Rung 3 again: the packages the machine tests deploy, driven by the same commands on loopback.
        packed-node = nixpkgs.legacyPackages.${system}.runCommand "packed-node"
          { nativeBuildInputs = [ nixpkgs.legacyPackages.${system}.python3 ]; __darwinAllowLocalNetworking = true; } ''
          export HOME=$TMPDIR
          python3 ${./nix/packed.py} ${(packed system).runtime}/bin/node-run \
            ${(packed system).conform}/bin/node-conform ${self.packages.${system}.accepted_job} \
            ${self.packages.${system}.accepted_job-reply-before-ack} ${self.packages.${system}.heartbeat}
          touch "$out"
        '';
        # Rung 5: two boots of Linux-as-wasm under a controlled host must reach the same memory, byte for byte.
        # About a minute of one core; the package is a fixed-output fetch, so nothing is fetched while it runs.
        unkernel-probe = nixpkgs.legacyPackages.${system}.runCommand "unkernel-probe" (unkernel system) ''
          export HOME=$TMPDIR
          python3 ${self}/experiments/unkernel_probe/check.py --no-stock
          touch "$out"
        '';
        # Rung 5 with the node in it: accepted_job as a static aarch64-linux program inside the guest equals
        # the native node line for line, and three boots are identical. About a minute; nothing is fetched.
        uk-node = nixpkgs.legacyPackages.${system}.runCommand "uk-node" (ukNode system) ''
          export HOME=$TMPDIR
          python3 ${self}/experiments/unkernel_probe/guest_node_check.py --quick
          touch "$out"
        '';
        # The same with the network device: one guest against a scripted peer, then three guests on one
        # virtual switch, each compared across fresh processes. About 45 s; no host socket is opened.
        unkernel-net-probe = nixpkgs.legacyPackages.${system}.runCommand "unkernel-net-probe" (unkernel system) ''
          export HOME=$TMPDIR
          python3 ${self}/experiments/unkernel_probe/net_check.py
          touch "$out"
        '';
        # The same guest with a block device (experiments/unkernel_probe/disk_check.py), offline.
        unkernel-disk = nixpkgs.legacyPackages.${system}.runCommand "unkernel-disk" (unkernel system) ''
          export HOME=$TMPDIR
          python3 ${self}/experiments/unkernel_probe/disk_check.py
          touch "$out"
        '';
        native-replay = nixpkgs.legacyPackages.${system}.runCommand "native-replay" (environment system) ''
          python3 ${self}/logic/check.py
          python3 ${self}/native/check_accepted_job.py
          touch "$out"
        '';
        scd-unified = nixpkgs.legacyPackages.${system}.runCommand "scd-unified"
          (environment system // { __darwinAllowLocalNetworking = true; }) ''
          cd ${self}
          export HOME=$TMPDIR
          python3 -m scd check \
            test_scaffold \
            test_schema_abi_v2 \
            test_ir_report \
            test_modal_cogen \
            test_capabilities \
            test_static_lib \
            test_export_trace \
            test_cli_e2e
          touch "$out"
        '';
      } // nixpkgs.lib.optionalAttrs (nixpkgs.lib.hasSuffix "-linux" system)
        # Rung 4: NixOS machine tests (real-vm, real-vm-mutant). They need KVM and a Linux builder.
        (import ./nix/vm.nix { pkgs = nixpkgs.legacyPackages.${system}; packages = packed system; }));
    };
}
