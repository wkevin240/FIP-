# Position des soldes issus des relevés bancaires

## Endpoint

\`GET /api/v1/treasury/cash-position/statement-balances\`

Permission : \`bank_statement:read\`. La réponse est strictement limitée à l'organisation du tenant authentifié.

Ce point de lecture expose les derniers soldes de clôture **rapportés par les relevés importés**. Il ne prétend pas fournir un solde bancaire en temps réel, une confirmation directe de la banque, un rapprochement comptable, ni une prévision de trésorerie.

## Règle de sélection

Pour chaque compte bancaire actif, FIP :

1. Détermine la date de la dernière transaction selon la dernière ligne source du lot (plus grand \`line_number\`), et non selon le maximum de date des mouvements. Le CSV_V2 conserve l'ordre du relevé ; la date de la dernière ligne est donc la borne d'évidence la moins ambiguë.
2. Retient le lot dont cette date est la plus récente.
3. Si plusieurs contenus différents ont la même dernière date de transaction, classe le compte \`AMBIGUOUS_LATEST_STATEMENT\` et ne publie aucun solde.
4. Les réimports byte-for-byte identiques (même SHA-256) ne créent pas d'ambiguïté.
5. Un dernier lot CSV_V1 ne contient pas de solde de clôture ; FIP ne réutilise donc jamais le solde d'un lot CSV_V2 plus ancien.

Les statuts sont :

- \`NO_IMPORTED_STATEMENT\` : aucun lot exploitable n'existe pour le compte.
- \`BALANCE_NOT_PROVIDED\` : le dernier lot est CSV_V1 ou ne porte pas de solde de clôture.
- \`AMBIGUOUS_LATEST_STATEMENT\` : plusieurs contenus différents partagent la dernière date de transaction.
- `SOURCE_EVIDENCE_UNAVAILABLE` : le dernier lot CSV_V2 porte un solde de clôture, mais le fichier source n'est pas conservé en base.
- \`BALANCE_AVAILABLE\` : un seul contenu distinct est présent à la dernière date et le lot est CSV_V2 avec un solde de clôture.

Le champ \`reported_closing_balance\` est renseigné uniquement pour \`BALANCE_AVAILABLE\`. Le champ `candidate_source_available` indique si les octets du fichier source sont encore conservés. Un hash stocké sans fichier conservé ne suffit pas à publier le solde : le compte reçoit `SOURCE_EVIDENCE_UNAVAILABLE` et le montant reste `null`. Les références du lot candidat et son hash SHA-256 permettent de retrouver la preuve source lorsqu'elle est conservée. Cet endpoint contrôle la présence déclarée des octets via `source_size_bytes` ; il ne relit pas ni ne recalcule le SHA-256 du fichier.

## Vérification ponctuelle de l'intégrité source

L'endpoint `POST /api/v1/treasury/bank-statements/imports/{import_id}/source-integrity-check` vérifie un import précis sans renvoyer le fichier. Il nécessite `bank_statement:read`, charge uniquement la source de cet import (limite d'import : 5 MiB), recalcule SHA-256 sur les octets conservés et compare également leur longueur à `source_size_bytes`.

Les statuts retournés sont :

- `VERIFIED` : le SHA-256 recalculé et la longueur correspondent aux métadonnées enregistrées.
- `SOURCE_UNAVAILABLE` : aucun octet source n'est conservé ; aucun hash actuel ne peut être calculé.
- `INTEGRITY_MISMATCH` : le hash ou la longueur diffère des métadonnées enregistrées.

Chaque contrôle ajoute un événement `BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED` à la chaîne d'audit du tenant, avec les hashes et tailles attendus/observés, sans inclure le contenu du fichier. Si l'écriture d'audit échoue, le contrôle ne renvoie pas de résultat présenté comme enregistré. Le téléchargement de la source applique la même vérification de hash et de longueur et continue à refuser un contenu altéré.

Ce contrôle établit uniquement que les octets conservés correspondent aux métadonnées d'import. Il ne prouve ni l'origine bancaire, ni l'exhaustivité du relevé, ni l'exactitude du solde. Il est ponctuel et par import ; il n'est pas exécuté sur chaque lecture de la position de trésorerie afin d'éviter de charger les BLOB de tous les comptes.

## Totaux et couverture

Les totaux sont calculés séparément par devise du compte bancaire. Aucune conversion FX et aucun total multidevise ne sont produits.

\`known_reported_balance_total\` additionne uniquement les comptes de la devise dont le solde est disponible. Il vaut \`null\` si aucun compte de cette devise n'a de solde publiable. Il peut être partiel : \`coverage_complete\` indique si tous les comptes bancaires actifs de cette devise ont un solde disponible.

La couverture globale est complète uniquement si l'organisation possède au moins un compte bancaire actif et si chacun de ces comptes dispose d'un solde publiable. Les comptes sans relevé, avec CSV_V1 ou avec une dernière date ambiguë restent visibles et réduisent la couverture.

## Limites explicites

- L'import est une preuve de provenance fournie par l'opérateur. La présence du fichier source ne prouve pas son origine bancaire. Le hash permet de contrôler l'intégrité seulement s'il est recalculé sur les octets conservés et comparé à la valeur stockée ; cet endpoint ne réalise pas ce recalcul.
- La date exposée est la date de transaction de la dernière ligne source, pas une date officielle de relevé ni une garantie d'exhaustivité de la période.
- Une absence de relevé plus récent ne prouve pas que le solde est actuel.
- Les soldes rapportés ne sont pas rapprochés automatiquement avec le grand livre.
- Aucun flux futur, facture non échue, paiement attendu, chèque en circulation ou prévision n'est inclus.
- Le endpoint ne crée ni ne modifie aucune donnée et ne remplace pas les contrôles de rapprochement bancaire.

Les tests utilisent uniquement des données de mécanique synthétiques, transactionnelles et rollback-scoped. Ils ne prouvent ni l'exactitude d'un relevé réel ni la position de trésorerie d'une entreprise. Aucune règle OHADA, SYSCOHADA ou fiscale n'est encodée dans cette fonctionnalité.
