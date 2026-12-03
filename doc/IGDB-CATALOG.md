# Catalogue maître Amethys — import IGDB actuel et publication statique

Le dépôt dédié est [Likounsee/Amethys-Catalog](https://github.com/Likounsee/Amethys-Catalog). Son site Pages est destiné à publier les données publiques du catalogue ; GitHub Pages n'est qu'un hébergeur statique interchangeable, pas une dépendance métier du launcher.

## Format distribué

Le catalogue maître appartient à Amethys : ses identifiants, son format public et ses règles de validation ne doivent pas dépendre d'un fournisseur de métadonnées. Dans SQLite, `amethys_id` est la clé primaire de `games`. Les identifiants IGDB et les identifiants de boutiques sont conservés séparément dans `game_source_ids` et pointent vers l'identifiant Amethys. Aujourd'hui, IGDB est uniquement le premier adaptateur d'ingestion Windows PC. Le pipeline construit temporairement une base SQLite depuis cette source, valide son intégrité, puis publie uniquement des fichiers compacts :

- `manifest.json` : version, compteurs maître et Boutique, couverture par boutique, empreintes SHA-256 et description des fragments.
- `index/games-index.json.zst` : index de recherche Boutique, limité aux fiches ayant au moins une identité commerciale vérifiée (boutique prise en charge, ID externe non vide, URL produit HTTPS sur le domaine officiel).
- `shards/{bucket}.json.zst` : toutes les fiches maîtres, y compris celles sans offre de boutique, avec crédits développeur/éditeur facultatifs, identités génériques de sources (`source_ids`) et identités de boutiques, partitionnées par plages d'ID Amethys.
- `metadata/genres.json` : liste des genres.

La base SQLite complète et ses 150 Mo décompressés restent des artefacts de construction temporaires : ils ne sont pas publiés et ne sont jamais téléchargés par défaut par les utilisateurs.


## Index Boutique et couverture (schéma catalogue 6)

Le manifeste distingue désormais `game_count` (toutes les fiches maîtres) et `store_product_count` (fiches ayant au moins une identité commerciale vérifiée). L'index de recherche est volontairement un sous-ensemble des shards. Le vérificateur garantit que chaque ID de l'index existe dans les shards et possède une identité commerciale officielle valide. Les promotions de l'index sont comparées aux promotions des fiches correspondantes, sans exiger que les fiches non commerciales apparaissent dans l'index.

Le manifeste publie aussi `coverage.storefront_games`, `coverage.games_without_valid_store_identity` et `coverage.by_store` (nombre de jeux et d'identités par boutique). Ces compteurs sont recalculés à partir des identités présentes dans les shards et vérifiés avant publication. Aucun jeu GOG, Epic, EA ou d'une autre boutique prise en charge n'est exclu au seul motif qu'il n'est pas sur Steam.

## Source officielle Steam

La documentation Steamworks actuelle recommande `IStoreService/GetAppList` plutôt que l'ancien `ISteamApps/GetAppList`, désormais obsolète à l'échelle du catalogue. Le service officiel permet une pagination par `last_appid`, avec un maximum de 50 000 résultats par appel, et peut limiter les résultats aux jeux. Il exige une clé Web API et doit rester un collecteur serveur ; aucune clé ne doit être intégrée au launcher ou publiée dans le dépôt. Les AppIDs Steam sont des identités de boutique, jamais des identifiants Amethys.

Le collecteur `scripts/collect_steam_store_catalog.py` et le workflow manuel `Official Steam store identity audit` téléchargent la liste officielle, puis comparent les AppIDs avec les identités `store:steam:{appid}` du registre. Le résultat est un artefact d'audit temporaire, jamais une publication automatique. Il requiert le secret `STEAM_WEB_API_KEY` dans les Actions du dépôt. Un titre identique ne suffit pas à fusionner automatiquement deux fiches : seules les correspondances d'identité vérifiables sont intégrées. Les AppIDs inconnus ou les rapprochements ambigus restent à examiner, sans création automatique d'identités à partir d'une simple similarité de nom.

### Prix régionaux : séparation identité / montant

`IStoreService/GetAppList` fournit les identités AppID, les dates de modification et `price_change_number`. Ce dernier est un signal indiquant qu'un prix a pu changer ; ce n'est ni un montant, ni une devise, ni un historique de prix. La documentation publique consultée ne décrit pas de méthode Steamworks permettant de lire les montants régionaux de tous les jeux. Il ne faut donc pas présenter cette liste comme une API de prix.

Le collecteur `scripts/collect_steam_prices_experimental.py` interroge actuellement un endpoint public Steam Storefront non documenté (`/api/appdetails`). Il est conservé comme outil expérimental isolé : exécution manuelle uniquement, maximum 50 AppIDs et 8 pays par lancement, temporisation et nouvelles tentatives bornées, observations marquées comme expérimentales, aucun branchement au workflow de publication. Les valeurs entières Steam sont conservées telles quelles ; aucune conversion en unités mineures ISO n'est déduite d'une devise ou d'un affichage formaté.

Le cache expérimental n'accepte que les observations récentes (6 heures), horodatées avec fuseau, non futures, issues de la source attendue, avec URL Steam officielle et valeurs structurées valides. Les entrées invalides ou expirées sont ignorées ; les autres entrées fraîches sont conservées entre échantillonnages. Les observations ne doivent jamais être promues dans les fichiers de production sans source documentée ou accord explicite du fournisseur, règles de rafraîchissement, validation des devises et conditions d'utilisation examinées.

Pour une intégration de production, privilégier un accord/API partenaire documenté avec Steam ou des flux officiels des boutiques concernées. En attendant, l'absence de prix doit rester explicite dans Amethys : pas de prix estimé, pas de conversion monétaire fabriquée et pas de promotion supposée.

## Consommation côté launcher

1. Télécharger `manifest.json` et comparer `catalog_version`.
2. Télécharger l'index compressé s'il est absent ou si son SHA-256 a changé.
3. Décompresser et conserver l'index pour la recherche hors ligne.
4. Pour afficher une fiche, calculer `bucket = amethys_id / bucket_size`, récupérer le fragment indiqué par `path_template`, vérifier son SHA-256 et le mettre en cache.
5. Conserver les fragments utilisés récemment et les supprimer selon une politique de cache bornée.

Le client doit dépendre d'un contrat de fournisseur abstrait, pas de GitHub : Pages est le premier adaptateur ; un serveur Amethys pourra ensuite servir le même manifeste et les mêmes fichiers.

## Identité stable

Le registre `catalogs/amethys-id-registry.json` est persistant et versionné dans ce dépôt. Chaque génération exige sa présence et échoue plutôt que de recréer des identifiants si le fichier manque. Les IDs connus ne sont jamais réattribués. Ne jamais supprimer ce registre.

## Secrets et génération

Les secrets `IGDB_CLIENT_ID` et `IGDB_CLIENT_SECRET` doivent être configurés dans les Actions secrets de ce dépôt. Ils ne sont pas transférés automatiquement depuis Amethys-Launcher. Le workflow s'exécute manuellement ou chaque lundi à 04:17 UTC.

Le catalogue est une base de fiches maîtres uniquement. Une fiche peut exister sans offre de boutique connue : les identités de magasins enrichissent la fiche, elles ne conditionnent plus son existence. La bibliothèque locale du PC (installations détectées, importées ou gérées) reste dans la base privée du Core. Catalogue mondial, possession, disponibilité commerciale et installation sont quatre notions distinctes.

## Évolution des sources

- Ne jamais utiliser un identifiant IGDB comme identifiant Amethys.
- Le registre Amethys conserve les correspondances génériques `source:external_id` vers Amethys ID (avec l'ancien mapping IGDB conservé pour compatibilité) ; les fiches publiques exposent aussi ces identités dans `source_ids` ; les IDs publiés ne sont jamais réattribués.
- Les prochains adaptateurs (éditeurs, boutiques ou autres sources autorisées) devront fournir des identifiants externes propres à leur source et être rapprochés d'une fiche Amethys existante avant de créer une nouvelle fiche.
- Les données de sources différentes doivent pouvoir coexister ; une source absente ou temporairement indisponible ne doit pas effacer les données déjà validées.
- Le format public (manifest, index, fragments) reste stable et indépendant du fournisseur d'hébergement. GitHub Pages n'est que l'hébergement actuel.
- IGDB pourra être retiré lorsque des sources officielles et autorisées couvriront suffisamment les besoins ; le launcher et les IDs Amethys ne devront pas avoir à changer.
