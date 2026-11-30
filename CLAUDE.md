# Consignes pour Claude Code

## Avant de modifier une description dans `labels.yaml`

mailsort apprend des corrections d'Alexis. Des descriptions de labels et des notes par
expéditeur ont pu être proposées par Claude, vérifiées par Jev et adoptées sur le VPS. Elles
vivent dans la base du VPS, pas dans le dépôt. Si une description est modifiée dans
`labels.yaml`, la version apprise de ce label est abandonnée au déploiement suivant : la
version d'Alexis l'emporte.

Avant de modifier la description d'un label dans `labels.yaml` :

1. Récupère l'export lisible de ce qui est appris, sur le VPS :

   ```bash
   ssh vps 'sudo cat /srv/mailsort/data/labels.learned.yaml'
   ```

   Le fichier est régénéré à chaque passage. S'il n'existe pas, rien n'a encore été appris.
2. Si ce label a une `description` ou des `sender_notes` dans l'export, pars de ce texte appris,
   pas de celui de `labels.yaml`. Montre-le à Alexis et demande-lui quoi garder avant d'écrire.
3. Si la description de `labels.yaml` reprend exactement le texte appris, le programme la
   marque comme adoptée : rien n'est redemandé à Jev, et cela ne coûte rien. Toute autre
   modification fait renoter tous les mails pour ce label (quelques centimes pour 1 000 mails).

Les notes d'expéditeur sont toujours gardées quand une description change. Pour voir aussi
l'historique et les dossiers en cours :

```bash
ssh vps 'site mailsort run --rm mailsort learned notes'
```
