\\ Davies-Pfenning modal sequent-calculus staging for Semantic Co-Design.
\\ Stage 0 (static) values have ordinary Shen types A.
\\ Stage 1 (residual) expressions have modal type (code A).
\\ Load under (tc +) to verify stage separation and tagless well-typedness.

(datatype code
  X : number;
  ___________
  [lit X] : (code number);

  A : (code number); B : (code number);
  ___________
  [add A B] : (code number);

  A : (code number); B : (code number);
  ___________
  [sub A B] : (code number);

  A : (code number); B : (code number);
  ___________
  [mul A B] : (code number);

  A : (code number); B : (code number);
  ___________
  [div A B] : (code number);

  A : (code number); B : (code number);
  ___________
  [mod A B] : (code number);

  A : (code number);
  ___________
  [u32 A] : (code number);

  A : (code number); B : (code number);
  ___________
  [eq A B] : (code boolean);

  A : (code number); B : (code number);
  ___________
  [lt A B] : (code boolean);

  A : (code number); B : (code number);
  ___________
  [le A B] : (code boolean);

  A : (code boolean); B : (code boolean);
  ___________
  [and A B] : (code boolean);

  A : (code boolean); B : (code boolean);
  ___________
  [or A B] : (code boolean);

  C : (code boolean); T : (code T1); E : (code T1);
  ___________
  [if C T E] : (code T1);

  I : (code number);
  ___________
  [at I] : (code number);

  ___________
  [len] : (code number);

  S : number;
  ___________
  [var S] : (code T1);

  S : number; E : (code T1); Body : (code T2);
  ___________
  [let S E Body] : (code T2);)

\\ Typed staging combinators (stage 0 -> stage 1).

(define c-lit
  { number --> (code number) }
  N -> [lit N])

(define c-add
  { (code number) --> (code number) --> (code number) }
  A B -> [add A B])

(define c-sub
  { (code number) --> (code number) --> (code number) }
  A B -> [sub A B])

(define c-mul
  { (code number) --> (code number) --> (code number) }
  A B -> [mul A B])

(define c-div
  { (code number) --> (code number) --> (code number) }
  A B -> [div A B])

(define c-mod
  { (code number) --> (code number) --> (code number) }
  A B -> [mod A B])

(define c-u32
  { (code number) --> (code number) }
  A -> [u32 A])

(define c-eq
  { (code number) --> (code number) --> (code boolean) }
  A B -> [eq A B])

(define c-lt
  { (code number) --> (code number) --> (code boolean) }
  A B -> [lt A B])

(define c-le
  { (code number) --> (code number) --> (code boolean) }
  A B -> [le A B])

(define c-and
  { (code boolean) --> (code boolean) --> (code boolean) }
  A B -> [and A B])

(define c-or
  { (code boolean) --> (code boolean) --> (code boolean) }
  A B -> [or A B])

(define c-if
  { (code boolean) --> (code A) --> (code A) --> (code A) }
  C T E -> [if C T E])

(define c-at
  { (code number) --> (code number) }
  I -> [at I])

(define c-len
  { --> (code number) }
  -> [len])

(define c-var
  { number --> (code number) }
  S -> [var S])

(define c-let-at
  { number --> (code A) --> ((code A) --> (code B)) --> (code B) }
  S E F -> [let S E (F [var S])])

(define c-let
  { (code A) --> ((code A) --> (code B)) --> (code B) }
  E F -> [let 0 E (F [var 0])])

\\ Typed staged examples verified under (tc +).

(define staged-pow
  { number --> (code number) --> (code number) }
  0 _ -> (c-lit 1)
  1 X -> X
  N X -> (c-mul X (staged-pow (- N 1) X)))

(define staged-square
  { (code number) --> (code number) }
  X -> (c-let X (/. V (c-mul V V))))

(define staged-vm-exec
  { (list (list number)) --> (list (code number)) --> (code number) --> (code number) }
  [] [Answer] _ -> Answer
  [[0] | Code] Stack Item -> (staged-vm-exec Code [Item | Stack] Item)
  [[1 N] | Code] Stack Item -> (staged-vm-exec Code [(c-lit N) | Stack] Item)
  [[2] | Code] [B A | Stack] Item -> (staged-vm-exec Code [(c-u32 (c-add A B)) | Stack] Item)
  [[3] | Code] [B A | Stack] Item -> (staged-vm-exec Code [(c-u32 (c-mul A B)) | Stack] Item))
