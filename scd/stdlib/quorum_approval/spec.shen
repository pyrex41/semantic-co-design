\\ Document Desk Quorum-Approval Node on the freestanding WASM core.
\\
\\ State: [Phase Docs PendingToken PendingDoc Token]
\\   Phase        : loading | ready
\\   Docs         : 2 bounded slots of
\\                  [Status DocId Quorum Approves Rejects CloseDurable DeliveredCount]
\\     Status         : free | pending | approved | rejected
\\     DocId          : positive submission identifier (0 when free)
\\     Quorum         : positive approval threshold (0 when free)
\\     Approves       : count of approve votes
\\     Rejects        : count of reject votes
\\     CloseDurable   : bool (true once terminal close record has been persisted)
\\     DeliveredCount : count of terminal delivery intents emitted in-memory
\\   PendingToken : volatile write token awaiting disk-ack for a terminal close (0 if none)
\\   PendingDoc   : volatile DocId for PendingToken (0 if none)
\\   Token        : monotonic durable checkpoint write token
\\
\\ Rejection precedence: any reject vote immediately transitions to rejected; approved
\\ is reached only when Rejects == 0 and Approves >= Quorum.
\\ Durable close + single delivery: a pending submission never emits a delivery intent;
\\ a terminal submission persists CloseDurable = true via write and emits one delivery
\\ notification [reply 0 delivered DocId] upon disk acknowledgement (written), never
\\ emitting a second delivery on retry-close or after crash/restart.

(define approval.empty-docs
  -> [[free 0 0 0 0 false 0] [free 0 0 0 0 false 0]])

(define approval.init
  _ _ -> [loading (approval.empty-docs) 0 0 0])

(define approval.step
  _ [restart] -> [(approval.init 0 0) [[read 0 0]]]
  State [loaded _ _ Found
         S0 D0 Q0 A0 R0 C0 E0
         S1 D1 Q1 A1 R1 C1 E1] ->
    [(approval.load State Found
       [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]]) []]
  State [written Tok] -> (approval.written State Tok)
  State [submit Req DocId Quorum] -> (approval.submit State Req DocId Quorum)
  State [vote Req DocId Decision] -> (approval.vote State Req DocId Decision)
  State [retry-close Req DocId] -> (approval.retry-close State Req DocId))

\\ ---- crash recovery from durable checkpoint row (key 0)

(define approval.load
  [_ _ _ _ Token] 1 Docs -> [ready Docs 0 0 (+ Token 1)]
  [_ _ _ _ Token] _ _ -> [ready (approval.empty-docs) 0 0 (+ Token 1)])

\\ ---- durable checkpoint write helpers

(define approval.commit
  [Phase [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]] PendingToken PendingDoc Token]
  Req Status Val ->
    (let Next (+ Token 1)
      [[Phase [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]] PendingToken PendingDoc Next]
       [[write Next 0
         S0 D0 Q0 A0 R0 C0 E0
         S1 D1 Q1 A1 R1 C1 E1]
        [reply Req Status Val]]]))

(define approval.commit-close
  [Phase [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]] _ _ Token]
  DocId Req Status ->
    (let Next (+ Token 1)
      [[Phase [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]] Next DocId Next]
       [[write Next 0
         S0 D0 Q0 A0 R0 C0 E0
         S1 D1 Q1 A1 R1 C1 E1]
        [reply Req Status DocId]]]))

\\ ---- bounded 2-slot submission table helpers

(define approval.find-doc
  _ [] _ -> -1
  DocId [[free _ _ _ _ _ _] | Docs] Slot -> (approval.find-doc DocId Docs (+ Slot 1))
  DocId [[_ DocId _ _ _ _ _] | _] Slot -> Slot
  DocId [_ | Docs] Slot -> (approval.find-doc DocId Docs (+ Slot 1)))

(define approval.free-slot
  [] _ -> -1
  [[free _ _ _ _ _ _] | _] Slot -> Slot
  [_ | Docs] Slot -> (approval.free-slot Docs (+ Slot 1)))

(define approval.get-doc
  0 [Doc | _] -> Doc
  N [_ | Docs] -> (approval.get-doc (- N 1) Docs))

(define approval.put-doc
  0 Doc [_ | Docs] -> [Doc | Docs]
  N Doc [Old | Docs] -> [Old | (approval.put-doc (- N 1) Doc Docs)])

\\ ---- document submission with positive quorum threshold

(define approval.submit
  [loading | Rest] Req _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready Docs PendingToken PendingDoc Token] Req DocId Quorum ->
    (if (not (and (> DocId 0) (> Quorum 0)))
        [[ready Docs PendingToken PendingDoc Token] [[reply Req bad_request DocId]]]
        (if (not (= (approval.find-doc DocId Docs 0) -1))
            [[ready Docs PendingToken PendingDoc Token] [[reply Req duplicate DocId]]]
            (approval.submit-slot
              (approval.free-slot Docs 0)
              [ready Docs PendingToken PendingDoc Token]
              Req DocId Quorum))))

(define approval.submit-slot
  -1 State Req DocId _ -> [State [[reply Req full DocId]]]
  Slot [ready Docs PendingToken PendingDoc Token] Req DocId Quorum ->
    (approval.commit
      [ready (approval.put-doc Slot [pending DocId Quorum 0 0 false 0] Docs)
       PendingToken PendingDoc Token]
      Req ok DocId))

\\ ---- reviewer voting with rejection precedence

(define approval.vote-status
  Approves Rejects Quorum ->
    (if (> Rejects 0)
        rejected
        (if (>= Approves Quorum)
            approved
            pending)))

(define approval.vote
  [loading | Rest] Req _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready Docs PendingToken PendingDoc Token] Req DocId Decision ->
    (if (not (or (= Decision approve) (= Decision reject)))
        [[ready Docs PendingToken PendingDoc Token] [[reply Req bad_request DocId]]]
        (approval.vote-slot
          (approval.find-doc DocId Docs 0)
          [ready Docs PendingToken PendingDoc Token]
          Req DocId Decision)))

(define approval.vote-slot
  -1 State Req DocId _ -> [State [[reply Req unknown_doc DocId]]]
  Slot [ready Docs PendingToken PendingDoc Token] Req _ Decision ->
    (approval.vote-doc
      Slot (approval.get-doc Slot Docs)
      [ready Docs PendingToken PendingDoc Token]
      Req Decision))

(define approval.vote-doc
  _ [approved DocId _ _ _ _ _] State Req _ ->
    [State [[reply Req closed DocId]]]
  Slot [Status DocId Quorum Approves Rejects CloseDurable DeliveredCount]
  [ready Docs PendingToken PendingDoc Token] Req Decision ->
    (let NewApproves (if (= Decision approve) (+ Approves 1) Approves)
      (let NewRejects (if (= Decision reject) (+ Rejects 1) Rejects)
        (let NextStatus (approval.vote-status NewApproves NewRejects Quorum)
          (if (= Status pending)
              (if (= NextStatus pending)
                  (approval.commit
                    [ready (approval.put-doc Slot
                             [pending DocId Quorum NewApproves NewRejects false 0] Docs)
                     PendingToken PendingDoc Token]
                    Req pending DocId)
                  (approval.commit-close
                    [ready (approval.put-doc Slot
                             [NextStatus DocId Quorum NewApproves NewRejects true 0] Docs)
                     PendingToken PendingDoc Token]
                    DocId Req NextStatus))
              (approval.commit
                [ready (approval.put-doc Slot
                         [NextStatus DocId Quorum NewApproves NewRejects CloseDurable DeliveredCount]
                         Docs)
                 PendingToken PendingDoc Token]
                Req NextStatus DocId))))))

\\ ---- disk acknowledgement: emit single terminal delivery intent

(define approval.written
  [ready Docs PendingToken PendingDoc Token] Tok ->
    (if (and (> PendingToken 0) (= Tok PendingToken))
        (approval.written-slot
          (approval.find-doc PendingDoc Docs 0)
          [ready Docs PendingToken PendingDoc Token])
        [[ready Docs PendingToken PendingDoc Token] []])
  State _ -> [State []])

(define approval.written-slot
  -1 [ready Docs _ _ Token] -> [[ready Docs 0 0 Token] []]
  Slot [ready Docs _ _ Token] ->
    (approval.emit-delivery
      Slot (approval.get-doc Slot Docs)
      [ready Docs 0 0 Token]))

(define approval.emit-delivery
  Slot [Status DocId Quorum Approves Rejects CloseDurable DeliveredCount]
  [ready Docs _ _ Token] ->
    (if (and (not (= Status pending)) (and (not (= Status free)) (= DeliveredCount 0)))
        [[ready (approval.put-doc Slot
                  [Status DocId Quorum Approves Rejects CloseDurable (+ DeliveredCount 1)] Docs)
          0 0 Token]
         [[reply 0 delivered DocId]]]
        [[ready Docs 0 0 Token] []]))

\\ ---- retry-close: never emit a second delivery once durably closed

(define approval.retry-close
  [loading | Rest] Req _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready Docs PendingToken PendingDoc Token] Req DocId ->
    (approval.retry-close-slot
      (approval.find-doc DocId Docs 0)
      [ready Docs PendingToken PendingDoc Token]
      Req DocId))

(define approval.retry-close-slot
  -1 State Req DocId -> [State [[reply Req unknown_doc DocId]]]
  Slot [ready Docs PendingToken PendingDoc Token] Req _ ->
    (approval.retry-close-doc
      Slot (approval.get-doc Slot Docs)
      [ready Docs PendingToken PendingDoc Token]
      Req))

(define approval.retry-close-doc
  Slot [Status DocId Quorum Approves Rejects CloseDurable DeliveredCount]
  [ready Docs PendingToken PendingDoc Token] Req ->
    (if (= Status pending)
        [[ready Docs PendingToken PendingDoc Token] [[reply Req still_pending DocId]]]
        (if (or CloseDurable (> DeliveredCount 0))
            [[ready Docs PendingToken PendingDoc Token] [[reply Req already_closed DocId]]]
            [[ready (approval.put-doc Slot
                      [Status DocId Quorum Approves Rejects true (+ DeliveredCount 1)] Docs)
              PendingToken PendingDoc Token]
             [[reply 0 delivered DocId] [reply Req delivered DocId]]])))
