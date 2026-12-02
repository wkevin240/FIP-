# Import des relevés bancaires — CSV_V1 et CSV_V2

## Objectif et limites

FIP peut enregistrer un profil de compte bancaire rattaché à un compte du grand livre, puis importer un relevé bancaire normalisé. Chaque lot, mouvement canonique et ligne source est conservé de façon append-only.

L'import constitue une preuve de provenance fournie par l'opérateur, pas une confirmation directe de la banque. Depuis la migration `20261129_0033`, les nouveaux lots conservent les octets exacts du CSV dans `bank_statement_imports.source_content` (PostgreSQL `BYTEA`), dans la même transaction que les mouvements normalisés. Le blob est chargé paresseusement : les réponses de métadonnées ne relisent pas les octets du fichier. La taille est stockée séparément et contrôlée par une contrainte PostgreSQL qui impose la cohérence entre taille et contenu. La limite de 5 MiB est appliquée par l'API et par cette contrainte. Le hash SHA-256 est recalculé avant chaque restitution ; l'accès au fichier original est tenant-scopé, réservé à la permission `bank_statement:read`, non mis en cache et ajouté à la chaîne d'audit sous `BANK_STATEMENT_SOURCE_ACCESSED`. Les imports créés avant cette migration conservent uniquement leur hash et leurs données normalisées : le fichier original ne peut pas être reconstitué et aucune fausse pièce n'est créée. Le stockage en base facilite l'atomicité mais augmente la taille des sauvegardes ; une politique de rétention et une éventuelle migration vers un stockage objet contrôlé restent à définir. Le fichier fourni par l'opérateur ne constitue toujours pas une confirmation directe de la banque. L'import ne rapproche pas automatiquement les mouvements avec les reçus clients, les factures, les paiements fournisseurs ou le grand livre. Il ne crée aucune écriture comptable et ne déduit aucune règle OHADA ou fiscale.

## Enregistrer un compte bancaire

POST /api/v1/treasury/bank-accounts/

Exemple de corps JSON :

    {
      "ledger_account_id": "ID_DU_COMPTE_DU_GRAND_LIVRE",
      "bank_name": "Nom de la banque",
      "account_name": "Compte d'exploitation",
      "currency_code": "XAF"
    }

Le compte du grand livre doit exister dans la même organisation et être actif. Un seul profil bancaire peut être associé à un compte du grand livre. Le profil est créé actif ; l'API actuelle ne fournit pas encore son cycle de désactivation. Son identité et sa devise sont immuables.

## Importer un relevé

POST /api/v1/treasury/bank-statements/imports/csv

- Multipart : treasury_bank_account_id, statement_file
- En-tête obligatoire : Idempotency-Key
- Permission : bank_statement:import
- Taille maximale : 5 MiB
- Maximum : 10 000 mouvements
- Encodage : UTF-8 ou UTF-8 avec BOM

Le CSV doit utiliser exactement cet en-tête, dans cet ordre :

    external_id,transaction_date,value_date,amount,description,reference

| Colonne | Règle |
|---|---|
| external_id | Identifiant source non vide, unique dans le fichier, 100 caractères maximum. |
| transaction_date | Date ISO YYYY-MM-DD obligatoire. |
| value_date | Date ISO facultative ; vide si inconnue. |
| amount | Montant décimal non nul, représentable à deux décimales sans perte ni arrondi. Les zéros décimaux redondants sont acceptés. Positif = crédit du compte bancaire ; négatif = débit. |
| description | Libellé non vide, 500 caractères maximum. |
| reference | Référence facultative, 100 caractères maximum. |

Les colonnes supplémentaires, colonnes manquantes, lignes mal formées, identifiants répétés dans le fichier, montants non finis ou montants qui exigeraient un arrondi provoquent un rejet 422 sans import partiel. Le format est détecté à partir de l'en-tête exact. CSV_V1 reste accepté pour les exports qui ne fournissent pas de soldes ; il ne permet aucune vérification de continuité. Pour une vérification arithmétique, utiliser CSV_V2 ci-dessous.



## CSV_V2 — soldes et continuité arithmétique

CSV_V2 est un contrat d'import FIP explicite destiné aux exports ou transformations qui conservent les soldes fournis par le relevé. L'en-tête doit être exactement :

    record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference

Le fichier contient, dans cet ordre :
1. une seule ligne OPENING_BALANCE en première position ;
2. une ou plusieurs lignes TRANSACTION dans l'ordre exact du relevé ;
3. une seule ligne CLOSING_BALANCE en dernière position.

Structure attendue (les valeurs entre chevrons sont des champs à remplacer par les valeurs du relevé réel ; ce bloc n'est pas un relevé de test) :

    record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference
    OPENING_BALANCE,,,,<solde_ouverture>,,,
    TRANSACTION,<identifiant_source>,<date_operation>,<date_valeur_ou_vide>,<montant_signe>,<solde_apres_mouvement>,<libelle>,<reference_ou_vide>
    CLOSING_BALANCE,,,,<solde_cloture>,,,

Pour chaque transaction, running_balance est le solde bancaire après le mouvement. FIP vérifie exactement, en Decimal à deux décimales, solde précédent + montant = running_balance, puis dernier running_balance = closing_balance. Les soldes d'ouverture et de clôture peuvent être nuls ou négatifs ; les mouvements doivent rester non nuls. Les lignes sont contrôlées dans leur ordre source : FIP ne les trie pas par date. Les lignes de solde ne deviennent pas des mouvements bancaires et ne sont pas comptées dans row_count.

Les soldes et soldes après mouvement sont conservés avec le lot et les mouvements. PostgreSQL répète le contrôle de continuité au commit via un trigger différé ; une écriture SQL directe ne peut donc pas contourner le contrôle arithmétique. Le hash canonique d'un mouvement CSV_V2 inclut son running_balance, afin qu'un même identifiant externe avec un solde différent soit rejeté comme conflit, et non accepté comme doublon. Le hash historique CSV_V1 reste inchangé pour préserver l'idempotence des imports antérieurs.

CSV_V2 vérifie la cohérence arithmétique des valeurs contenues dans le fichier fourni. Cela ne prouve pas que le fichier provient directement de la banque : l'origine bancaire reste à confirmer par un canal ou document bancaire indépendant. CSV_V1 et CSV_V2 ne créent aucune écriture comptable.

## Restituer le fichier source original

`GET /api/v1/treasury/bank-statements/imports/{import_id}/source` restitue les octets exacts du CSV conservé. L'endpoint exige `bank_statement:read`, vérifie à nouveau le SHA-256 avant l'envoi, utilise `Content-Disposition` en pièce jointe et des en-têtes `no-store` / `nosniff`. Chaque accès autorisé réussi ajoute `BANK_STATEMENT_SOURCE_ACCESSED` à la chaîne Audit. Les anciens lots dont `source_available` vaut `false` répondent 404 : aucun fichier n'est reconstruit à partir des lignes normalisées.

## Idempotence et doublons

Le SHA-256 du fichier brut et le compte bancaire déterminent la requête idempotente. La répétition de la même clé avec le même compte et le même contenu retourne le lot initial. La réutilisation de la clé avec un autre compte ou un autre contenu est rejetée 409.

L'identifiant externe est unique par compte bancaire. Si un identifiant existe déjà avec le même hash de ligne, la nouvelle ligne est conservée comme DUPLICATE et référence le mouvement existant. Si le même identifiant est présenté avec un contenu différent, tout le lot est rejeté 409 : FIP ne remplace pas silencieusement un mouvement antérieur.

Les verrous transactionnels PostgreSQL sérialisent les imports concurrents par clé d'idempotence et par identifiant externe. Le lot, les nouveaux mouvements, les lignes de provenance et l'événement Audit sont créés dans une transaction atomique.

## Intégrité et audit

- Les profils bancaires sont tenant-scopés et rattachés à un compte du grand livre de la même organisation par clé étrangère composite.
- L'auteur du profil et l'auteur de l'import doivent être des utilisateurs actifs avec une adhésion active au tenant.
- Chaque mouvement référence son lot source ; chaque ligne d'import doit pointer vers un mouvement du même compte bancaire et avec le même identifiant externe et le même hash.
- CSV_V2 exige des soldes d'ouverture et de clôture et un solde après chaque mouvement ; PostgreSQL revérifie la continuité arithmétique au commit.
- Les compteurs du lot sont revérifiés par des triggers différés au commit.
- Les mouvements, lots et lignes de provenance sont immuables au niveau PostgreSQL.
- La migration `20261202_0061` révoque le privilège `TRUNCATE` de `PUBLIC` et du rôle runtime configuré sur les profils bancaires, lots, mouvements et lignes source. Des triggers PostgreSQL `BEFORE TRUNCATE` bloquent aussi l'opération, y compris lorsqu'elle est lancée par un rôle privilégié ; les quatre tables ne peuvent donc pas être vidées en contournant les protections `UPDATE`/`DELETE`.
- Avant d'installer les triggers, la migration vérifie aussi les privilèges effectifs et les rôles que le runtime peut assumer (appartenances directes ou transitives). Si un rôle hérité ou assumable conserve `TRUNCATE` sur une table protégée, la migration échoue avec SQLSTATE `42501` ; un DBA doit corriger l'appartenance ou l'ACL puis relancer. Une révocation directe sur le runtime ne suffit pas à neutraliser un `SET ROLE`.
- L'événement BANK_STATEMENT_IMPORTED est ajouté à la chaîne Audit dans la même transaction.

## Endpoints de lecture

- GET /api/v1/treasury/bank-accounts/
- GET /api/v1/treasury/bank-statements/imports/{import_id}
- GET /api/v1/treasury/bank-statements/imports/{import_id}/source (restitution du fichier original, si disponible)
- GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions

Les rôles Manager et Auditor disposent uniquement des permissions de lecture. Les rôles Accountant, Admin et Owner peuvent enregistrer un profil bancaire et importer un relevé.

## Contrat de réponse

Le détail d'un lot expose format_version, opening_balance et closing_balance. Les mouvements exposent running_balance lorsqu'il est disponible ; ces champs sont null pour les imports CSV_V1 historiques ou nouveaux.

## Prochaine étape fonctionnelle

La prévisualisation des reçus candidats reste disponible en lecture seule. Les décisions humaines sont maintenant conservées dans un registre d'événements append-only ; elles ne modifient ni le mouvement bancaire ni le reçu source. La comptabilisation au grand livre demeure une étape distincte et non implémentée.

## Prévisualiser les reçus clients candidats

L'endpoint en lecture seule suivant expose les reçus clients qui pourraient correspondre à un mouvement bancaire :

`GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-receipt-candidates?limit=20`

Permission : `treasury_receipt_matching:read`. L'accès est accordé aux rôles Accountant, Manager et Auditor ; Owner et Admin conservent leurs permissions globales.

La recherche est volontairement conservatrice et explicable :

- seuls les mouvements bancaires positifs (crédits) sont éligibles ;
- un reçu peut être proposé si son montant et sa date de réception correspondent exactement au montant et à la date d'opération du mouvement, dans la devise du compte bancaire ;
- un reçu peut aussi être signalé lorsque son numéro correspond exactement à la référence bancaire ou à l'identifiant externe, même si le montant, la date ou la devise diffère ; ces écarts sont alors explicitement exposés ;
- les références ne sont pas recherchées dans le libellé libre ;
- aucune tolérance de date, conversion de devise, égalité partielle ou rapprochement approximatif n'est supposé ;
- les candidats multiples, les mouvements concurrents de même montant/date et les listes tronquées sont signalés comme ambigus.

Les statuts `NOT_APPLICABLE`, `NO_CANDIDATE`, `CANDIDATE_FOUND`, `EVIDENCE_INCOMPLETE`, `AMBIGUOUS` et `REFERENCE_CONFLICT` décrivent uniquement le résultat de la recherche. Même un candidat unique n'est pas une confirmation bancaire. L'endpoint ne crée aucune association, n'alloue aucun reçu, ne modifie aucun mouvement, ne poste aucune écriture et ne produit aucun événement d'audit de mutation. Une décision humaine et un workflow persistant de rapprochement restent nécessaires.

La réponse expose également le lot source, son format, son hash SHA-256 et la ligne importée exacte. `source_available` indique que les octets originaux sont conservés avec une taille cohérente ; `source_sha256_verified` confirme que le hash recalculé correspond au contenu ; `source_line_available` confirme qu'une ligne `IMPORTED` du même lot référence le mouvement avec le même identifiant externe et le même `row_hash`. Un candidat exact dont une de ces preuves manque ou diverge reçoit `EVIDENCE_INCOMPLETE` et ne peut pas être proposé. Le fichier fourni par l'opérateur ne constitue toujours pas, à lui seul, une confirmation indépendante de la banque.

## Contrat PostgreSQL de la prévisualisation

Le service de prévisualisation est également exercé contre PostgreSQL dans
`backend/tests/integration/test_customer_receipt_bank_matching_postgres.py`.
La suite vérifie les frontières entre organisations, l'égalité exacte des
montants/dates/devises, les conflits de référence, les mouvements bancaires
concurrents et la troncature des candidats. Elle utilise une transaction
annulée à la fin de chaque test ; aucune donnée métier n'est conservée.

La CI exécute cette suite après les migrations et les tests d'intégrité des
relevés bancaires. Les tests SQLite du dossier `tests/unit` restent utiles
pour les cas rapides, mais ne remplacent pas ce contrat PostgreSQL.


## Registre persistant des rapprochements reçus / banque

Le workflow persistant utilise les routes suivantes :

- POST `/api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals`
- POST `.../customer-reconciliation/proposals/{proposal_id}/confirm`
- POST `.../customer-reconciliation/proposals/{proposal_id}/reject`
- POST `.../customer-reconciliation/confirmations/{confirmation_event_id}/reversal`
- GET `.../customer-reconciliation/events`

Chaque écriture exige une clé `idempotency_key` propre à l'acteur et au mouvement. Une proposition n'est acceptée que si la prévisualisation retourne un candidat unique, non ambigu, avec égalité exacte du montant, de la date d'opération et de la devise, et si les octets du relevé passent le contrôle SHA-256 avec une ligne `IMPORTED` dont le `row_hash` correspond au mouvement. Les références seules ne suffisent jamais à proposer une confirmation.

Le registre `bank_reconciliation_events` conserve les événements `PROPOSED`, `CONFIRMED`, `REJECTED` et `REVERSED`, avec une séquence tenant/mouvement, le lien vers l'événement précédent, l'acteur, l'heure UTC, la raison éventuelle et un instantané JSON de la preuve utilisée lors de la proposition. Cet instantané conserve le hash du lot, le numéro de ligne, le `row_hash` et les résultats des vérifications SHA-256/provenance. Les octets source restent ceux du lot d'import ; ils ne deviennent pas une confirmation indépendante de la banque.

La base PostgreSQL verrouille le mouvement et le reçu, impose la séquence et les transitions autorisées, exige un acteur membre actif du tenant, interdit l'auto-confirmation et l'auto-rejet par le proposant, interdit l'auto-annulation par le confirmateur, et empêche qu'un reçu soit simultanément confirmé contre deux mouvements différents. Les événements ne peuvent être ni modifiés, ni supprimés, ni tronqués. Les événements Audit correspondants sont ajoutés dans la même transaction.

Séparation des rôles actuelle : Accountant peut proposer ; Manager peut confirmer, rejeter et renverser ; Auditor dispose de la lecture seule ; Owner et Admin conservent leurs permissions globales. Le contrôle maker-checker reste aussi appliqué par PostgreSQL pour les accès SQL directs. Après un rejet ou un renversement, une nouvelle proposition peut être enregistrée comme nouvel événement ; aucun historique n'est écrasé.

Ce workflow n'alloue pas le reçu à une facture, ne crée pas de paiement, ne poste aucune écriture et ne modifie pas le grand livre. Le rapprochement signifie uniquement qu'un utilisateur autorisé a confirmé la correspondance opérationnelle entre les deux sources. Il ne certifie pas l'authenticité bancaire du fichier importé.


## Liaison entre rapprochement confirmé et grand livre

Le rapprochement confirmé peut désormais être relié à une écriture déjà
comptabilisée. Cette opération ne crée ni ne poste d'écriture : elle établit
une preuve de provenance entre l'événement de rapprochement et un
`JournalEntry` dont le statut est déjà `POSTED`.

Routes :

- POST `/api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/confirmations/{confirmation_event_id}/ledger-links`
- GET `.../customer-reconciliation/confirmations/{confirmation_event_id}/ledger-links`

La création du lien est réservée à Accountant via
`treasury_receipt_matching:link_ledger`. Manager et Auditor disposent de la
lecture ; Owner et Admin conservent leurs permissions globales.

Avant d'enregistrer le lien, le service et PostgreSQL vérifient notamment :

- que l'événement est la confirmation active la plus récente du mouvement ;
- que le fichier source original est conservé et que ses octets correspondent
  à son empreinte SHA-256 enregistrée ;
- que le mouvement est un encaissement positif et que son montant/devise
  correspondent toujours au reçu et au compte bancaire ;
- que l'écriture est déjà `POSTED`, que son créateur et son comptabilisateur
  sont distincts, et que sa date appartient à une période fiscale du même tenant ;
- que chaque ligne du journal possède exactement sa ligne de grand livre ;
- que le compte général associé au compte bancaire est débité une seule fois
  du montant exact du mouvement, sans autre débit, et que le total crédité
  est égal au même montant ;
- que l'auteur du lien est un membre actif du tenant et n'est pas le
  confirmateur du rapprochement.

Le registre `bank_reconciliation_ledger_links` est append-only et tenant-scopé.
Une écriture déjà liée doit être renversée avant qu'un lien de remplacement
puisse être créé ; le nouveau lien conserve alors le numéro de séquence et
l'identifiant du lien précédent. Le statut courant de l'écriture liée
(`POSTED` ou `REVERSED`) reste visible dans l'historique. Tant que le dernier
lien pointe vers une écriture `POSTED`, la confirmation de rapprochement ne
peut pas être renversée. L'écriture liée doit d'abord être renversée ; la
décision de rapprochement peut ensuite être renversée par un acteur autorisé.
Cette règle est contrôlée par le service et par un trigger PostgreSQL, avec le
verrou du mouvement bancaire comme point de sérialisation commun.

Le compte de contrepartie n'est pas déduit d'un code OHADA ni choisi
automatiquement. Il reste dans l'écriture existante, soumise au processus
comptable déjà en place. Les écritures multi-débits, les écarts de date,
l'absence du fichier original ou les lignes de grand livre incohérentes sont
refusés. Le grand livre n'est pas modifié par la création du lien.

Cette liaison prouve une cohérence entre les données conservées par FIP ; elle
ne certifie pas indépendamment l'authenticité du relevé transmis par
l'opérateur et ne constitue pas une confirmation bancaire externe.


## Contrat API PostgreSQL de la liaison au grand livre

La suite `backend/tests/integration/test_customer_receipt_bank_matching_postgres.py`
exerce également les routes HTTP de liaison au grand livre à travers
l'application FastAPI et le moteur PostgreSQL réel. Elle utilise un jeton
d'accès signé, les dépendances d'authentification et de permission de
production, ainsi que la portée tenant issue de l'adhésion active. Seule la
dépendance de session est redirigée vers la transaction PostgreSQL annulée
du test.

Les scénarios vérifient la création HTTP (201), la répétition idempotente,
le rejet d'une clé d'idempotence réutilisée avec une autre écriture (409),
la lecture de l'historique, le refus d'une écriture par le rôle Manager
(403), l'exigence d'authentification (401) et l'absence de divulgation d'un
mouvement appartenant à un autre tenant (404).

Ces tests ne remplacent pas un test de concurrence multi-connexion. Ils
vérifient le contrat HTTP, l'authentification, les permissions et les
transactions PostgreSQL dans une seule session de test isolée.


## Concurrence multi-connexion du lien comptable

Le contrat PostgreSQL inclut un scénario exécuté avec deux sessions SQLAlchemy
et deux PID PostgreSQL distincts. Les deux requêtes démarrent simultanément
pour le même rapprochement confirmé, la même écriture déjà postée et la même
clé d'idempotence.

Le résultat attendu est une seule ligne persistée dans
`bank_reconciliation_ledger_links`, le même identifiant retourné aux deux
appelants et un seul événement `BANK_RECONCILIATION_LEDGER_LINKED` dans la
chaîne d'audit. Une nouvelle commande avec une autre clé d'idempotence doit
être refusée tant que le lien précédent reste actif.

Comme le service valide le lien en verrouillant d'abord le mouvement bancaire,
ce test exerce la sérialisation sur des connexions physiques indépendantes et
vérifie que le replay concurrent ne crée ni deuxième lien ni deuxième
événement d'audit.

Pour rendre les lignes visibles aux deux connexions, le test crée
temporairement un tenant isolé et valide ses fixtures. Un nettoyage ciblé
supprime ensuite toutes les lignes de ce tenant et ses utilisateurs. Le
nettoyage est limité au test PostgreSQL CI ; il ne fait pas partie du code
applicatif et n'est jamais exécuté sur une base métier.

## Course concurrent : création d'un lien comptable contre renversement du rapprochement

Un test PostgreSQL multi-connexion démarre simultanément deux commandes sur le
même mouvement bancaire : la création d'un lien vers une écriture déjà postée
et le renversement de la confirmation de rapprochement.

Les deux commandes utilisent des sessions SQLAlchemy et des PID PostgreSQL
distincts. Elles doivent toutes deux être prêtes avant le déclenchement de la
barrière de départ.

Le contrat attendu est exclusif :

- si la création du lien obtient le verrou du mouvement en premier, elle est
  validée ; le renversement attend, constate le lien vers une écriture encore
  POSTED et répond HTTP 409 ;
- si le renversement obtient le verrou en premier, il est validé ; la création
  du lien attend, constate que la confirmation n'est plus l'événement actif
  et répond HTTP 409.

Dans les deux ordres possibles, exactement une commande réussit. Le registre
ne peut donc pas contenir simultanément un lien actif créé après un
renversement, ni un renversement validé malgré un lien actif. Le test vérifie
également l'unicité de l'événement d'audit correspondant et l'intégrité de la
chaîne Audit après la course.

Le tenant de test est temporairement validé pour être visible par les deux
connexions, puis supprimé par le nettoyage dédié du test PostgreSQL CI. Aucun
enregistrement métier n'est conservé.


## Vue consolidée du cycle de rapprochement

L'endpoint en lecture seule suivant rassemble l'état courant du rapprochement client/bank et sa dernière liaison comptable :

`GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/status`

Il exige la permission `treasury_receipt_matching:read`. La réponse expose le mouvement bancaire (date, montant, devise et références), le dernier événement de rapprochement et, lorsqu'une confirmation est active ou vient d'être renversée, la dernière liaison vers le grand livre avec le statut courant de l'écriture liée.

États exposés :

| État | Signification |
|---|---|
| `UNMATCHED` | Aucun événement de rapprochement n'existe pour le mouvement. |
| `PROPOSAL_PENDING` | La dernière décision est une proposition qui attend un décideur. |
| `REJECTED` | La dernière proposition a été rejetée. |
| `CONFIRMED_NOT_LINKED` | La correspondance est confirmée, sans liaison au grand livre. |
| `LINKED_TO_POSTED_ENTRY` | La confirmation possède une liaison vers une écriture actuellement POSTED. |
| `LINKED_ENTRY_REVERSED` | La confirmation reste active, mais l'écriture liée a été renversée ; le rapprochement peut alors être renversé ou recevoir un lien de remplacement selon le workflow existant. |
| `REVERSED` | Le rapprochement a été renversé. Si une liaison comptable existait, son écriture doit déjà être REVERSED. |

Pour un état `REVERSED`, la réponse peut conserver le résumé de la dernière liaison historique afin que l'utilisateur voie quelle écriture a soutenu la confirmation annulée. Ce résumé n'est pas une liaison active. Pour une nouvelle proposition après rejet ou renversement, l'endpoint décrit le dernier événement et ne présente pas une ancienne liaison comme active.

Cette lecture n'écrit ni événement d'audit ni donnée métier : elle projette les registres append-only existants et le statut courant de l'écriture. Elle ne crée aucune correspondance, allocation, écriture ou validation automatique. Les incohérences entre un événement de renversement et le statut de l'écriture liée provoquent une réponse 409 plutôt qu'un état synthétique trompeur.

Le contrat PostgreSQL est exercé via l'API FastAPI réelle : le test couvre l'état sans événement, la confirmation sans lien, le lien vers une écriture POSTED, le renversement de l'écriture puis celui du rapprochement. Il vérifie également la chaîne d'audit après les mutations.


## File de travail des rapprochements clients / banque

L'endpoint en lecture seule suivant fournit une file paginée des mouvements
d'un compte bancaire et de leur dernier état de rapprochement :

`GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/customer-reconciliation/worklist`

Permission : `treasury_receipt_matching:read`.

Paramètres :
- `status` : filtre optionnel sur l'un des états exposés ci-dessous ;
- `start_date` et `end_date` : bornes inclusives sur la date d'opération ;
- `limit` : 1 à 100 mouvements (50 par défaut) ;
- `cursor` : curseur opaque renvoyé par la page précédente.

La pagination est keyset, triée par date d'opération décroissante puis par
identifiant décroissant. Le curseur est lié au tenant, au compte, au filtre d'état et aux
bornes de dates utilisés lors de la première requête ; il est rejeté (422) s'il
est réutilisé avec un autre périmètre. Il ne remplace jamais le contrôle tenant :
chaque requête vérifie l'appartenance du compte à l'organisation authentifiée.

États de la file :
- `NOT_APPLICABLE` désigne un débit bancaire (montant négatif) sans
  événement de rapprochement client : un débit ne constitue pas un encaissement
  client et ne doit pas apparaître comme `UNMATCHED` dans cette file ;
- `UNMATCHED`, `PROPOSAL_PENDING`, `REJECTED`,
  `CONFIRMED_NOT_LINKED`, `LINKED_TO_POSTED_ENTRY`,
  `LINKED_ENTRY_REVERSED` et `REVERSED` décrivent le cycle des crédits
  bancaires et les événements persistés ;
- `INTEGRITY_CONFLICT` signale soit une liaison qui pointe vers une écriture
  absente ou dans un état incompatible, soit un événement de rapprochement client
  attaché à un débit bancaire. Dans ce dernier cas, le blocker
  `CUSTOMER_RECONCILIATION_EVENT_ON_BANK_OUTFLOW` est exposé explicitement.

Chaque page est lue dans une seule instruction SQL : les mouvements, le dernier
événement, la dernière liaison et le statut de l'écriture sont observés dans le
même snapshot PostgreSQL. La file ne fait aucune mutation, ne crée aucun audit
et ne déclenche aucune proposition ou comptabilisation. Elle ne retourne pas
de total global : les éléments et le curseur décrivent uniquement la page
courante.

Le contrat est couvert par un test PostgreSQL passant par FastAPI et JWT :
pagination sans doublon, filtre d'état, bornes de dates, curseur invalide ou
réutilisé avec d'autres filtres, authentification, compte hors tenant et
absence d'effet sur le nombre d'événements Audit.


## Synthèse de contrôle du rapprochement client / banque

L'endpoint en lecture seule suivant expose une synthèse à l'échelle du compte,
indépendante de la pagination de la file de travail :

`GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/customer-reconciliation/summary`

Permission : `treasury_receipt_matching:read`.

Les paramètres facultatifs `start_date` et `end_date` appliquent des bornes
inclusives sur la date d'opération. La réponse expose le nombre de mouvements,
le nombre et le montant des entrées et sorties, le mouvement net signé, ainsi
qu'une ventilation par état de rapprochement. Les montants restent des
`Decimal` dans la devise du compte ; les sorties sont présentées en valeur
positive dans `outflow_amount`, tandis que `net_movement` conserve le signe
des mouvements sources. La ventilation `status_totals[].signed_amount`
conserve également le signe d'origine.

Tous les états sont retournés, y compris avec des compteurs et montants nuls.
Les débits sans événement restent `NOT_APPLICABLE` dans le périmètre des
encaissements clients ; ils contribuent néanmoins aux sorties de trésorerie.
Les incohérences restent visibles sous `INTEGRITY_CONFLICT` et ne sont pas
reclassées comme des opérations normales.

La synthèse est calculée dans une seule instruction SQL groupée, à partir du
même composant de classification que la file paginée. Elle ne dépend donc pas
de la page consultée et ne mélange pas des comptes ou des devises différents.
Elle ne crée aucune proposition, décision, allocation, écriture ou entrée
d'audit. Le test PostgreSQL via FastAPI/JWT vérifie les totaux, la ventilation
par état, les filtres de dates, le résultat vide, l'isolation tenant,
l'authentification et l'absence de mutation du journal Audit.



## Synthèse de portefeuille de trésorerie — rapprochement client / banque

L'endpoint en lecture seule suivant consolide les indicateurs de rapprochement
de tous les comptes bancaires d'une organisation :

`GET /api/v1/treasury/bank-statements/customer-reconciliation/portfolio-summary`

Permission : `treasury_receipt_matching:read`.

Les paramètres facultatifs `start_date` et `end_date` filtrent les dates
d'opération avec des bornes inclusives. La réponse retourne une ligne par
compte bancaire, y compris les comptes sans mouvement dans la période. Chaque
ligne conserve sa propre devise et expose les entrées, les sorties, le
mouvement net signé et la ventilation par état.

Aucun total monétaire n'est calculé entre comptes : les montants de devises
différentes ne sont jamais additionnés. Les comptes inactifs restent visibles
avec leur indicateur `is_active`, afin de ne pas masquer l'historique d'un
compte désactivé. Un compte sans mouvement retourne des compteurs et montants
nuls pour tous les états.

La projection est calculée dans une instruction SQL groupée à partir du même
composant de classification que la file et la synthèse par compte. Elle ne
crée aucune proposition, décision, allocation, écriture ou entrée d'audit.
Le test PostgreSQL via FastAPI/JWT vérifie l'isolation tenant, les devises
séparées, les comptes sans mouvement, les bornes de dates, l'authentification
et l'absence de mutation du journal Audit.


## Rapprochements AR/AP et clôture de période

Les événements de rapprochement client et fournisseur, ainsi que leurs liens
vers le grand livre, participent désormais au verrouillage des périodes
fiscales. Les services verrouillent la période configurée avant le mouvement
bancaire et les sources associées ; les triggers PostgreSQL de la migration
`20261201_0053` répètent cette protection pour les insertions SQL directes.

Une nouvelle proposition, décision, annulation ou liaison comptable est
refusée lorsque la période configurée est CLOSED. Une répétition exacte d'un
événement ou d'un lien déjà persisté reste une lecture idempotente et peut être
restituée après clôture. Les dates qui ne correspondent à aucune période
configurée restent explicitement hors de ce verrouillage.

La protection sérialise ces mutations avec les snapshots de clôture ; elle ne
prouve pas l'authenticité indépendante du relevé bancaire et ne transforme pas
un rapprochement confirmé en preuve de règlement externe.


## Supplier-payment reconciliation event immutability

The `supplier_payment_bank_reconciliation_events` table is the append-only
history for matching bank debits to supplier payments. Migration
`20261130_0040` already rejects row-level UPDATE and DELETE through
`trg_supplier_payment_bank_reconciliation_events_append_only`. Those row
triggers do not run for PostgreSQL `TRUNCATE`.

Migration `20261202_0064` closes that statement-level path:

- revoke `TRUNCATE` from `PUBLIC` and the configured API runtime role;
- inspect direct and transitive role membership, including roles that the
  runtime can assume with `SET ROLE`, and abort with SQLSTATE `42501` if a
  reachable role retains the privilege;
- install `trg_supplier_payment_bank_reconciliation_events_no_truncate`,
  a `BEFORE TRUNCATE FOR EACH STATEMENT` trigger using the existing
  `reject_supplier_payment_mutation()` function. A privileged attempt is
  rejected with SQLSTATE `55000`.

The downgrade removes the new trigger but deliberately does not restore
`TRUNCATE` to `PUBLIC` or the runtime role.

The read-only runtime preflight verifies both append-only boundaries on this
event table: the existing row-level UPDATE/DELETE trigger and the new
statement-level TRUNCATE trigger. It checks their exact event masks, enabled
state, absence of filters/arguments, public SECURITY INVOKER function target,
PL/pgSQL language, zero-argument signature and reviewed function body. A
missing or altered guard is a critical finding; preflight does not repair
catalog drift.

This check is limited to the event table's UPDATE/DELETE/TRUNCATE immutability
boundary. It does not replace the existing INSERT lifecycle state-machine
trigger or the separate cross-domain reversal guard added by migration
`20261130_0041`. Those business validation triggers remain distinct controls
and are not counted in the two immutability guards reported by this preflight
inventory. The checks are point-in-time and cannot prevent a database
superuser from changing objects after preflight completes.

CI exercises the migration's inherited-role rejection on a disposable
PostgreSQL database, verifies that a privileged TRUNCATE is rejected, and
temporarily disables/replaces the guard metadata to prove preflight fails
closed. No supplier payment, bank transaction, reconciliation event or other
business row is created by these drift tests; temporary catalog changes are
restored during cleanup.


## Reconciliation fiscal-period lock trigger verification

Migration `20261201_0053` installs four `BEFORE INSERT FOR EACH ROW` triggers
that serialize reconciliation evidence and ledger-link insertions with fiscal
period closing:

| Table | Trigger |
| --- | --- |
| `bank_reconciliation_events` | `trg_00_bank_reconciliation_event_period_lock` |
| `supplier_payment_bank_reconciliation_events` | `trg_00_supplier_payment_reconciliation_event_period_lock` |
| `bank_reconciliation_ledger_links` | `trg_00_bank_reconciliation_ledger_link_period_lock` |
| `supplier_payment_bank_reconciliation_ledger_links` | `trg_00_supplier_payment_reconciliation_ledger_link_period_lock` |

All four call `public.fip_guard_reconciliation_period_lock()`. The function
resolves the bank transaction date from the event or its referenced event,
then calls `fip_lock_open_periods_for_dates()` before the insert proceeds.
This makes those inserts participate in the same period-lock serialization
boundary as close-run creation. Dates with no configured fiscal period remain
outside that period-lock operation, as documented for the existing mutation
guard.

The read-only runtime preflight now checks all four trigger definitions,
enabled modes, absence of column/WHEN filters and trigger arguments, public
function target, SECURITY INVOKER mode, PL/pgSQL language, zero-argument
signature and normalized function body against migration `20261201_0053`.
A missing, disabled or altered guard is a critical finding. The inventory
reports the four guards in JSON and text output.

This is a point-in-time verification of the period-lock triggers, not a
general audit of reconciliation event immutability or ledger-link correctness.
It does not replace the separate append-only and lifecycle triggers, and it
cannot prevent a database superuser from changing objects after preflight
completes. CI proves detection of a disabled period-lock trigger and a
replacement function body using disposable PostgreSQL catalog changes that
are restored during cleanup; no reconciliation or accounting business rows
are created by those drift checks.


## Cross-domain reconciliation and linked-journal reversal guards

Migrations `20261129_0038` and `20261130_0041` install database triggers that
protect the relationship between customer/supplier bank reconciliations and
posted journal entries.

The runtime preflight now inventories four existing triggers:

| Table | Trigger | Purpose |
| --- | --- | --- |
| `bank_reconciliation_events` | `trg_bank_reconciliation_event_guard_ledger_link` | A customer reconciliation reversal cannot precede reversal of its latest linked journal entry. |
| `bank_reconciliation_ledger_links` | `trg_bank_reconciliation_ledger_link_z_cross_domain_guard` | Prevents a journal entry already linked to a supplier reconciliation from also being linked to a customer reconciliation. |
| `supplier_payment_bank_reconciliation_ledger_links` | `trg_supplier_recon_ledger_link_cross_domain_guard` | Enforces the reciprocal customer/supplier ledger-link exclusivity. |
| `supplier_payment_bank_reconciliation_events` | `trg_supplier_payment_reconciliation_linked_entry_reversal_guard` | A supplier reconciliation reversal cannot precede reversal of its latest linked journal entry. |

Migration `20261202_0065` also corrects two identifiers originally
declared longer than PostgreSQL's 63-byte identifier limit in migration
`20261130_0041`. PostgreSQL had silently stored truncated names. The
supplier ledger-link cross-domain trigger now has the explicit name
`trg_supplier_recon_ledger_link_cross_domain_guard`; its existing TRUNCATE
guard is named `trg_supplier_recon_ledger_links_no_truncate`. The migration
renames the existing triggers only; it does not change their functions or
behavior. Its downgrade restores the exact previously stored 63-byte names.

The customer and supplier reversal guards intentionally allow a reversal when
there is no ledger link for the event being reversed. When a link exists, its
latest linked journal entry must already have status `REVERSED`. The two
cross-domain link guards serialize on the target journal-entry row and reject
a link when the same entry is already associated with the opposite
reconciliation domain.

The supplier reversal trigger is intentionally conditional:
`WHEN (NEW.event_type = 'REVERSED')`. The preflight reads the deparsed trigger
definition with `pg_get_triggerdef` and extracts its `WHEN` expression.
Parentheses and PostgreSQL's presentation-only text/varchar casts are normalized
outside SQL string literals. Identifier case is normalized, but literal case and
literal contents are preserved; a changed event value or predicate fails the check.

For all four guards, the read-only preflight checks presence, enabled mode,
exact BEFORE ROW INSERT event mask, absence of column filters and trigger
arguments, the expected public SECURITY INVOKER PL/pgSQL function, its
zero-argument signature and the normalized function body installed by the
corresponding migration. Missing, disabled, retargeted, filtered or
body-drifted guards produce critical findings. The JSON and text summaries
report five reconciliation-integrity guards: the four cross-domain/lifecycle
guards plus the customer source-evidence guard, separately from append-only
and period-lock controls.

This is a point-in-time catalog verification. It does not prove that a
reconciliation is economically correct, that a bank statement is authentic,
or that every application-level transition is authorized; it verifies that
these specific database invariants remain installed. A database superuser can
still change catalog objects after preflight completes.

CI tests disable a real guard, replace each reviewed function body with a
non-enforcing body, and replace the supplier reversal WHEN predicate with a
different event value. The runtime preflight must fail closed. The privileged
CI connection restores the original definitions in cleanup. These tests
change only disposable PostgreSQL catalog metadata and create no customer
receipts, supplier payments, reconciliation events, ledger links or journal
entries.


## Supplier-payment reconciliation ledger-link immutability

Migration `20261130_0041` installs two append-only protections on
`public.supplier_payment_bank_reconciliation_ledger_links`:

| Trigger | PostgreSQL boundary |
| --- | --- |
| `trg_supplier_payment_bank_reconciliation_ledger_links_immutable` | BEFORE ROW UPDATE OR DELETE |
| `trg_supplier_recon_ledger_links_no_truncate` | BEFORE STATEMENT TRUNCATE |

Both invoke the same public trigger function, whose catalog identifier is
`fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut`. The source
migration spells the identifier with an additional trailing `ation`, but that
spelling exceeds PostgreSQL's 63-byte identifier limit and PostgreSQL stores
the truncated 63-byte name shown here. The function rejects the operation with
SQLSTATE `55000` and is shared by the row-level and statement-level triggers.

The read-only runtime preflight now verifies both trigger definitions, enabled
modes, absence of column filters, WHEN predicates and trigger arguments, the
public SECURITY INVOKER PL/pgSQL function target, zero-argument signature and
reviewed function body. A missing, disabled, retargeted, filtered or
body-drifted guard is a critical finding. The JSON and text summaries expose
the two ledger-link immutability guards separately from the supplier
reconciliation event guards.

This is a point-in-time catalog check. It does not prove that a ledger link is
economically correct or that the linked journal entry remains POSTED; those
lifecycle and cross-domain invariants are enforced by separate INSERT guards
and application workflows. A database superuser can still alter catalog
objects after preflight completes.

CI verifies that the runtime preflight detects a disabled row guard and a
replacement non-enforcing function body. A separate privileged PostgreSQL
test first asserts that the link table is empty, then attempts TRUNCATE and
requires SQLSTATE `55000`; it confirms that the row count is unchanged. If the
CI table is unexpectedly non-empty, the test stops before issuing TRUNCATE. These tests create no
payment, reconciliation, ledger-link or journal-entry business rows and do
not modify staging or production databases.

## Customer-receipt reconciliation source-evidence guard

Customer receipt previews now distinguish source-byte availability, SHA-256
verification and exact imported-row provenance. A candidate is actionable only
when all three are valid:

- the original statement bytes are retained and their byte length matches the
  recorded source size;
- the SHA-256 digest recalculated from those bytes matches the import's
  recorded content hash;
- an `IMPORTED` line in that same import points to the bank transaction with
  the same external identifier and row hash.

An otherwise exact receipt candidate is returned as `EVIDENCE_INCOMPLETE`
when any source check fails. The proposal service rejects it before persisting
a reconciliation event.

Migration `20261202_0066` adds
`trg_01_bank_reconciliation_source_evidence_guard` on
`bank_reconciliation_events`. Its SECURITY INVOKER function locks and checks
the bank transaction, customer receipt and bank account in the same lock order
as the existing event-state trigger, then the retained import and exact imported
line, before accepting a `PROPOSED` event. It recalculates the
source SHA-256, requires the imported line's `row_hash` to match the movement,
and independently enforces positive amount plus exact receipt amount, operation
date and bank-account currency. It verifies whether the recorded matching basis
actually agrees with the receipt number and the bank reference/external ID.

The persisted JSON snapshot is compared field-by-field with those locked source
rows: transaction/import identifiers, source format and hashes, line number and
status, bank date/amount/currency/reference, receipt identifier/number/customer,
receipt date/amount/currency, verification flags and matching basis. This
prevents a direct SQL caller from storing a plausible but forged evidence
snapshot even when the original file itself is valid. PostgreSQL 15's built-in
`sha256(bytea)` is used; no extension is installed. The runtime preflight
checks the trigger's presence, enabled mode, definition, function identity
and reviewed function body.

These checks establish integrity and traceability of the file supplied to
FIP. They do not establish that the file was independently issued by the bank.
The import and reconciliation workflow still requires human review and does
not create a ledger posting automatically.

