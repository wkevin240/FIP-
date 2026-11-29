# Import des relevés bancaires — CSV_V1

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

Les colonnes supplémentaires, colonnes manquantes, lignes mal formées, identifiants répétés dans le fichier, montants non finis ou montants qui exigeraient un arrondi provoquent un rejet 422 sans import partiel. CSV_V1 ne transporte pas de solde d'ouverture, de solde de clôture ni de solde après mouvement : FIP ne vérifie donc pas encore la continuité arithmétique du relevé.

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
- Les compteurs du lot sont revérifiés par des triggers différés au commit.
- Les mouvements, lots et lignes de provenance sont immuables au niveau PostgreSQL.
- L'événement BANK_STATEMENT_IMPORTED est ajouté à la chaîne Audit dans la même transaction.

## Endpoints de lecture

- GET /api/v1/treasury/bank-accounts/
- GET /api/v1/treasury/bank-statements/imports/{import_id}
- GET /api/v1/treasury/bank-statements/imports/{import_id}/source (restitution du fichier original, si disponible)
- GET /api/v1/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions

Les rôles Manager et Auditor disposent uniquement des permissions de lecture. Les rôles Accountant, Admin et Owner peuvent enregistrer un profil bancaire et importer un relevé.

## Prochaine étape fonctionnelle

La prochaine tranche pourra proposer des candidats de rapprochement entre les mouvements bancaires importés et les reçus clients. Elle devra rester explicable et non automatique tant qu'un utilisateur n'a pas confirmé la correspondance.