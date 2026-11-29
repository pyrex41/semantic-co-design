\\ NAT lease ownership (router-nlb) on the freestanding WASM core.
\\
\\ State: [Phase Slots Now Audit Token]
\\   Phase : loading | ready
\\   Slots : 2 bounded tuple slots [Status Key Owner Backend Idle Resv Recov]
\\           Status free | active | standby; Idle/Resv are absolute deadlines;
\\           Recov is the recovered deadline (0 until a crash recovery).
\\   Now   : logical time (durable)
\\   Audit : [TookAt Prior] of the last takeover (Now, prior effective deadline)
\\   Token : monotonic durable write token
\\
\\ Effective deadline = Recov when set, else max(Idle, Resv). A takeover is only
\\ granted when Now >= effective deadline. Recovery sets
\\ Recov = max(Idle, Resv, Recov), preserving owner and backend (idempotent).
\\ Every mutation emits one durable single-row write to key 0.

(define lease.empty
  -> [[free 0 0 0 0 0 0] [free 0 0 0 0 0 0]])

(define lease.init
  _ _ -> [loading (lease.empty) 0 [0 0] 0])

(define lease.step
  _ [restart] -> [(lease.init 0 0) [[read 0 0]]]
  State [loaded _ _ Found Now S0 K0 O0 B0 I0 R0 C0 S1 K1 O1 B1 I1 R1 C1] ->
    [(lease.load State Found Now
       [[S0 K0 O0 B0 I0 R0 C0] [S1 K1 O1 B1 I1 R1 C1]]) []]
  State [written _] -> [State []]
  State [allocate Req Key Owner Backend IdleTtl ResvTtl] ->
    (lease.allocate State Req Key Owner Backend IdleTtl ResvTtl)
  State [replicate Req Key Owner Backend Idle Resv] ->
    (lease.replicate State Req Key Owner Backend Idle Resv)
  State [takeover Req Key Owner IdleTtl ResvTtl] ->
    (lease.takeover State Req Key Owner IdleTtl ResvTtl)
  State [advance Req Delta] -> (lease.advance State Req Delta)
  State [lookup Req Key] -> (lease.lookup State Req Key))

\\ ---- helpers

(define lease.max
  A B -> (if (> A B) A B))

(define lease.effective
  Idle Resv Recov -> (if (> Recov 0) Recov (lease.max Idle Resv)))

(define lease.find
  _ [] _ -> -1
  Key [[_ Key _ _ _ _ _] | _] Idx -> Idx
  Key [_ | Slots] Idx -> (lease.find Key Slots (+ Idx 1)))

(define lease.free-slot
  [] _ -> -1
  [[free _ _ _ _ _ _] | _] Idx -> Idx
  [_ | Slots] Idx -> (lease.free-slot Slots (+ Idx 1)))

(define lease.get
  0 [Slot | _] -> Slot
  N [_ | Slots] -> (lease.get (- N 1) Slots))

(define lease.put
  0 Slot [_ | Slots] -> [Slot | Slots]
  N Slot [Old | Slots] -> [Old | (lease.put (- N 1) Slot Slots)])

(define lease.valid
  A B C D E -> (and (> A 0) (and (> B 0) (and (> C 0) (and (> D 0) (> E 0))))))

(define lease.valid4
  A B C D -> (and (> A 0) (and (> B 0) (and (> C 0) (> D 0)))))

(define lease.commit
  [Phase [[S0 K0 O0 B0 I0 R0 C0] [S1 K1 O1 B1 I1 R1 C1]] Now Audit Token] Req Status Val ->
    (let Next (+ Token 1)
      [[Phase [[S0 K0 O0 B0 I0 R0 C0] [S1 K1 O1 B1 I1 R1 C1]] Now Audit Next]
       [[write Next 0 Now S0 K0 O0 B0 I0 R0 C0 S1 K1 O1 B1 I1 R1 C1]
        [reply Req Status Val]]]))

\\ ---- crash recovery: restore the effective deadline, keep owner/backend

(define lease.recover-slot
  [free Key Owner Backend Idle Resv Recov] -> [free Key Owner Backend Idle Resv Recov]
  [Status Key Owner Backend Idle Resv Recov] ->
    [Status Key Owner Backend Idle Resv (lease.max (lease.max Idle Resv) Recov)])

(define lease.load
  [_ _ _ _ Token] 1 Now [S0 S1] ->
    [ready [(lease.recover-slot S0) (lease.recover-slot S1)] Now [0 0] (+ Token 1)]
  [_ _ _ _ Token] _ _ _ -> [ready (lease.empty) 0 [0 0] (+ Token 1)])

\\ ---- allocation: assign active owner/backend/deadlines and persist

(define lease.allocate
  [loading | Rest] Req _ _ _ _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  State Req Key Owner Backend IdleTtl ResvTtl ->
    (if (lease.valid Key Owner Backend IdleTtl ResvTtl)
        (lease.allocate-at State Req Key Owner Backend IdleTtl ResvTtl)
        [State [[reply Req bad_request Key]]]))

(define lease.allocate-at
  [ready Slots Now Audit Token] Req Key Owner Backend IdleTtl ResvTtl ->
    (lease.allocate-slot (lease.find Key Slots 0) (lease.free-slot Slots 0)
      [ready Slots Now Audit Token] Req Key Owner Backend IdleTtl ResvTtl))

(define lease.allocate-slot
  -1 -1 State Req Key _ _ _ _ -> [State [[reply Req full Key]]]
  -1 Free [ready Slots Now Audit Token] Req Key Owner Backend IdleTtl ResvTtl ->
    (lease.commit
      [ready (lease.put Free [active Key Owner Backend (+ Now IdleTtl) (+ Now ResvTtl) 0] Slots)
       Now Audit Token]
      Req ok Key)
  _ _ State Req Key _ _ _ _ -> [State [[reply Req duplicate Key]]])

\\ ---- replication: standby copy coexists, never claims ownership

(define lease.replicate
  [loading | Rest] Req _ _ _ _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  State Req Key Owner Backend Idle Resv ->
    (if (lease.valid Key Owner Backend Idle Resv)
        (lease.replicate-at State Req Key Owner Backend Idle Resv)
        [State [[reply Req bad_request Key]]]))

(define lease.replicate-at
  [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv ->
    (lease.replicate-slot (lease.find Key Slots 0) (lease.free-slot Slots 0)
      [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv))

(define lease.replicate-slot
  -1 -1 State Req Key _ _ _ _ -> [State [[reply Req full Key]]]
  -1 Free [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv ->
    (lease.commit
      [ready (lease.put Free [standby Key Owner Backend Idle Resv 0] Slots) Now Audit Token]
      Req ok Key)
  Found _ [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv ->
    (lease.replicate-found (lease.get Found Slots) Found
      [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv))

(define lease.replicate-found
  [active _ _ _ _ _ _] _ State Req Key _ _ _ _ -> [State [[reply Req active_here Key]]]
  _ Found [ready Slots Now Audit Token] Req Key Owner Backend Idle Resv ->
    (lease.commit
      [ready (lease.put Found [standby Key Owner Backend Idle Resv 0] Slots) Now Audit Token]
      Req ok Key))

\\ ---- takeover: only once Now has reached the prior effective deadline

(define lease.takeover
  [loading | Rest] Req _ _ _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  State Req Key Owner IdleTtl ResvTtl ->
    (if (lease.valid4 Key Owner IdleTtl ResvTtl)
        (lease.takeover-at State Req Key Owner IdleTtl ResvTtl)
        [State [[reply Req bad_request Key]]]))

(define lease.takeover-at
  [ready Slots Now Audit Token] Req Key Owner IdleTtl ResvTtl ->
    (lease.takeover-slot (lease.find Key Slots 0)
      [ready Slots Now Audit Token] Req Key Owner IdleTtl ResvTtl))

(define lease.takeover-slot
  -1 State Req Key _ _ _ -> [State [[reply Req unknown Key]]]
  Found [ready Slots Now Audit Token] Req Key Owner IdleTtl ResvTtl ->
    (lease.takeover-grant (lease.get Found Slots) Found
      [ready Slots Now Audit Token] Req Key Owner IdleTtl ResvTtl))

(define lease.takeover-grant
  [_ _ _ Backend Idle Resv Recov] Found [ready Slots Now Audit Token]
  Req Key Owner IdleTtl ResvTtl ->
    (let Eff (lease.effective Idle Resv Recov)
      (if (>= Now Eff)
          (lease.commit
            [ready (lease.put Found [active Key Owner Backend (+ Now IdleTtl) (+ Now ResvTtl) 0] Slots)
             Now [Now Eff] Token]
            Req ok Eff)
          [[ready Slots Now Audit Token] [[reply Req too_early Eff]]])))

\\ ---- logical clock and lookup

(define lease.advance
  [loading | Rest] Req _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready Slots Now Audit Token] Req Delta ->
    (if (> Delta 0)
        (lease.commit [ready Slots (+ Now Delta) Audit Token] Req ok (+ Now Delta))
        [[ready Slots Now Audit Token] [[reply Req bad_request 0]]]))

(define lease.lookup
  [loading | Rest] Req _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready Slots Now Audit Token] Req Key ->
    (lease.lookup-slot (lease.find Key Slots 0) [ready Slots Now Audit Token] Req Key))

(define lease.lookup-slot
  -1 State Req _ -> [State [[reply Req unknown 0]]]
  Found [ready Slots Now Audit Token] Req _ ->
    (lease.lookup-reply (lease.get Found Slots) [ready Slots Now Audit Token] Req))

(define lease.lookup-reply
  [Status _ Owner _ _ _ _] State Req -> [State [[reply Req Status Owner]]])
