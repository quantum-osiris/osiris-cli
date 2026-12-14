# Quantum reference

## T1 and T2 coherence times, the difference and the limit
T1 (energy relaxation) is how long a qubit in 1 lasts before it decays to 0. T2 (dephasing, coherence) is how long the phase of a superposition lasts. T2 is at most twice T1: T2 <= 2*T1. T2 is often shorter than that because of extra dephasing.

## Ramsey, T2* and Hahn echo: which noise an echo removes
A Ramsey sequence (H, wait, H) measures T2*, which includes slow drifts. A Hahn echo puts one X pulse halfway through the wait. It cancels slow (static, low-frequency) dephasing noise. It does not cancel fast or white noise, or T1 relaxation.

## Dynamical decoupling: CPMG, XY4, staggered
Decoupling pulses during idle time cancel slow noise. CPMG repeats one pulse axis, so it protects only some states well and pulse errors add up. XY4 alternates X and Y pulses, so it protects any state and cancels pulse errors on both axes to first order. Staggering the pulses on neighbouring qubits also cancels ZZ crosstalk.

## SWAP gate cost in CNOTs
A SWAP gate takes 3 CNOTs (or 3 CZ with single-qubit gates): cx a,b; cx b,a; cx a,b.

## Toffoli (CCX) decomposition and T gate count
The standard Toffoli decomposition uses 7 T gates (T and T-dagger) and 6 CNOTs, plus 2 Hadamards.

## CZ and CNOT gates
CZ flips the phase of 11 only. It is symmetric: either qubit can be called the control. A CNOT is a CZ with a Hadamard on the target before and after.

## Hadamard gate
H turns 0 into an equal superposition (|0>+|1>)/sqrt(2), and 1 into (|0>-|1>)/sqrt(2). H applied twice is the identity: the qubit returns to its original state. HXH = Z and HZH = X.

## Phase gates: Z, S, T
Each multiplies the 1 part of the state by a phase and leaves 0 alone: Z by pi (-1), S by pi/2 (i), T by pi/4. So T*T = S, S*S = Z, and four T gates make a Z.

## Rotation gates: probability after ry or rx
After ry(a) or rx(a) on a fresh qubit the probability of reading 1 is sin(a/2) squared: pi/2 gives 1/2, pi/3 gives 1/4 (0.25), 2*pi/3 gives 3/4, pi gives 1. rz alone changes no probability. SX is the square root of X: applied twice it is X.

## Pauli matrices, commutators and eigenvalues
XY = iZ, YZ = iX, ZX = iY. Different Paulis anticommute. [X, Z] = -2iY, so it is proportional to Y. Every Pauli has eigenvalues +1 and -1. The plus state has X eigenvalue +1 and the minus state has -1. 0 and 1 have Z eigenvalues +1 and -1.

## Bell pair statevector and singlet
The Bell pair (|00>+|11>)/sqrt(2) has the statevector [0.707, 0, 0, 0.707]. Make it with H on one qubit, then CNOT. The singlet is (|01>-|10>)/sqrt(2): X on both qubits, then H on the first, then CNOT. It always reads opposite bits.

## GHZ, W and cluster states
GHZ is (|00..0>+|11..1>)/sqrt(2). W is an equal superposition of every string with exactly one 1. A cluster (graph) state is H on every qubit, then CZ between neighbours. Measured directly, a cluster state reads every string equally often.

## Superdense coding
Sends two bits with one qubit and a shared Bell pair (H on qubit 0, CNOT 0 to 1). The sender applies nothing for 00, X for 01, Z for 10, or Z and X for 11. The receiver decodes with CNOT 0 to 1, then H on qubit 0.

## Teleportation
Moves an unknown state using one Bell pair and two classical bits. The original is destroyed, and nothing arrives before the classical bits do.

## Phase kickback
With the target in the minus state (X then H), a CNOT leaves the target alone and flips the phase of the control. So a control in plus becomes minus, and a Hadamard then reads 1.

## Mach-Zehnder interferometer
On one qubit: H, a phase rz(phi), H. It reads 1 with probability sin(phi/2) squared. A phase of pi always reads 1.

## Oracle calls: Grover, Deutsch-Jozsa, Bernstein-Vazirani, Shor
Grover search needs about (pi/4)*sqrt(N) oracle calls for N items; classical search needs about N/2. Deutsch-Jozsa and Bernstein-Vazirani need one call. Shor's algorithm factors in polynomial time.

## No-cloning: why an unknown quantum state cannot be copied
The no-cloning theorem: quantum evolution is linear, so no operation copies every unknown state.

## Entanglement, faster-than-light signalling and CHSH
No, entanglement cannot send information faster than light: each side alone sees only random results. The CHSH value is at most 2 classically and 2*sqrt(2), about 2.83, in quantum mechanics (the Tsirelson bound).

## Pure and mixed states
A pure state is one state vector. A mixed state is a statistical (probabilistic) mixture of them, described by a density matrix. Its purity Tr(rho^2) is 1 when pure and less than 1 when mixed.

## Logical and physical qubits
A physical qubit is one hardware device. A logical qubit is encoded across many physical qubits by an error-correcting code, so that errors can be found and fixed.

## Error-correcting codes: the smallest, distance, repetition
The smallest code that corrects any one-qubit error needs 5 physical qubits, the [[5,1,3]] code. Steane's uses 7 and Shor's 9. A distance d code corrects (d-1)/2 errors. The 3-qubit repetition code corrects one bit flip and no phase flips.

## Surface code error threshold and size
The threshold is roughly 1% error per gate (0.5% to 1% for realistic noise): below it, a bigger code is better. A rotated distance d surface code uses d^2 data qubits and d^2-1 measurement qubits.

## Randomized benchmarking
Runs random Clifford sequences of growing length to measure the average error per gate. State preparation and measurement errors do not affect it.

## Native gates on IBM, Quantinuum and IonQ hardware
IBM Heron processors use CZ as the native two-qubit gate, with RZ, SX and X. IBM Eagle used ECR. A CNOT is compiled into those. Quantinuum H-series uses ZZPhase (RZZ) and connects every qubit to every other. IonQ uses the Molmer-Sorensen or ZZ gate.

## Transpiling a Qiskit circuit
Transpiling rewrites a circuit for one backend: it chooses the physical qubits, adds SWAPs to fit the coupling map, and converts to native gates. In Qiskit: generate_preset_pass_manager(optimization_level=3, backend=backend).run(circuit).

## Bit order in Qiskit and DNA-Lang results
Qubit 0 is the rightmost bit of a result. Flipping only qubit 0 of two reads 01.

## Error mitigation and error correction
Mitigation (zero-noise extrapolation, probabilistic error cancellation, readout mitigation) estimates noise-free averages from more shots. Correction encodes logical qubits and fixes errors as the circuit runs.

## Variational algorithms: VQE and QAOA
A classical optimizer tunes a short parameterized circuit. VQE looks for a ground-state energy, QAOA for a good solution to a combinatorial problem. Barren plateaus, where gradients vanish, limit both.
