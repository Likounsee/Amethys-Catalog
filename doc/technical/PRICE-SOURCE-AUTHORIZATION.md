# Autorisation des sources de prix

Le catalogue public ne publie que des observations issues d'une source explicitement autorisée pour le cas d'usage Amethys.

## Registre

Le registre `catalogs/approved-price-sources.json` est la seule liste d'autorisation utilisée par le générateur et le vérificateur de publication.

Sa valeur initiale est volontairement vide :

```json
{
  "schema_version": 1,
  "sources": []
}
```

Une entrée ne peut être ajoutée qu'après examen documenté des conditions du fournisseur et confirmation que l'autorisation couvre explicitement :

- l'affichage des prix dans Amethys Launcher ;
- la redistribution des observations dans le catalogue statique public Amethys, si ce mode est utilisé ;
- les territoires, boutiques et identifiants produit concernés ;
- la conservation, la fréquence de rafraîchissement et la fraîcheur des observations ;
- les obligations d'attribution, les URLs, les liens affiliés éventuels et les limites de débit.

Format d'une entrée approuvée :

```json
{
  "source": "provider-source-id",
  "approval_reference": "référence vérifiable de l'accord et de sa portée"
}
```

Ne jamais mettre de clé API, jeton, cookie ou secret dans ce registre ou dans le feed de prix. Les secrets doivent rester dans GitHub Actions Secrets ou dans le service backend autorisé.

## Contrôles automatiques

- Le générateur rejette tout prix dont `source` n'est pas dans le registre.
- Le collecteur Steam Storefront expérimental reste interdit, même si quelqu'un l'ajoute par erreur au registre.
- Le vérificateur post-publication recontrôle la provenance de chaque observation du sidecar.
- Une liste vide signifie qu'aucune source n'est autorisée et qu'aucun prix régional ne peut être publié.
- La CI de release du Launcher exige des prix non vides et frais ; elle ne doit pas être contournée pour produire une release.

Les fixtures de tests utilisent une autorisation temporaire locale au test. Elles ne modifient jamais le registre de production.
