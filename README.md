# mailsort

Tri automatique des e-mails Gmail par Jev. Les spécifications sont dans [`documentation/`](documentation) :

- [Tri automatique des e-mails par jev](documentation/Tri%20automatique%20des%20e-mails%20par%20jev.md) : la v1, en production ;
- [Spec v2.1 — corrections et gestion des erreurs](documentation/Spec%20v2.1%20%E2%80%94%20corrections%20et%20gestion%20des%20erreurs.md) ;
- [Spec v2 — tri qui apprend de mes corrections](documentation/Spec%20v2%20%E2%80%94%20tri%20qui%20apprend%20de%20mes%20corrections.md) ;
- [Spec — Surveillance du VPS](documentation/Spec%20%E2%80%94%20Surveillance%20du%20VPS.md) : le système commun de surveillance, développé dans un autre dépôt.

## Développement

```bash
uv sync                  # installe les dépendances dans .venv
uv run mailsort --help   # liste les commandes
uv run pytest            # tests
uv run ruff check .      # lint
```

## Secrets

Le dépôt ne contient que des modèles `*.example`. Pour chacun, dupliquer le fichier sans le
suffixe `.example` et le remplir. Les fichiers réels sont ignorés par git.

| Modèle | Fichier réel | Contenu |
| --- | --- | --- |
| `.env.example` | `.env` | Clé Jev, version de Jev, chemins, adresses de l'utilisateur |
| `credentials.json.example` | `credentials.json` | Client OAuth Google (téléchargé depuis la console) |
| — | `token.json` | Jeton Gmail, écrit par `mailsort auth` (droits 600) |

## Configurer l'accès Gmail (une seule fois)

Dans la [console Google Cloud](https://console.cloud.google.com/) :

1. **Créer un projet** (par exemple « mailsort ») et le sélectionner.
2. **Activer l'API Gmail** : APIs & Services → Library → « Gmail API » → Enable.
3. **Écran de consentement** : Google Auth Platform → Get started. Nom de l'app « mailsort »,
   ton adresse comme e-mail d'assistance et de contact, audience **External**.
4. **Compléter Branding** (sinon « Publish app » reste grisé avec le message « complete your
   configuration on the Branding page ») : Google Auth Platform → Branding.
   - Application home page : `https://alexisbaud.github.io/mailsort/`
   - Application privacy policy link : `https://alexisbaud.github.io/mailsort/privacy.html`
   - Authorized domains : `alexisbaud.github.io`

   Ces deux pages sont dans [`docs/`](docs/), publiées par GitHub Pages depuis la branche
   `main`. Aucune vérification Google n'est faite sur ces liens : il faut seulement qu'ils
   existent.
5. **Passer l'app en production** : Google Auth Platform → Audience → **Publish app**, puis
   confirmer. En statut « Testing », le jeton expirerait au bout de 7 jours. Aucune
   vérification Google n'est nécessaire pour un usage personnel.
6. **Créer le client OAuth** : Google Auth Platform → Clients → Create client → type
   **Desktop app** → Create → **Download JSON**. Enregistrer le fichier à la racine du projet
   sous le nom `credentials.json` (modèle : `credentials.json.example`).

Puis, sur le Mac, lancer un passage à blanc. Il ne modifie rien dans Gmail : il affiche
combien de mails iraient dans chaque label, combien n'en auraient aucun, et le total trié
(détail par mail dans un CSV). Par défaut sur les 200 derniers mails ; `--all` pour toute la
boîte, `--limit N` ou `--query "…"` pour un autre périmètre.

Il liste aussi chaque mail qui irait dans 🤔 To Review, avec ses scores et la raison, puis compte
les mails par raison (`--no-review` masque la liste). Il montre enfin ce que la synchronisation
ferait, sans rien écrire (ni dans Gmail, ni dans la base : elle tourne sur une copie jetée
ensuite) : labels à créer, renommer ou recréer, écritures interrompues à remettre d'accord,
corrections repérées (détail dans `sync-dry-run-….csv`), gestes annulés, ✉️ To Reply à retirer,
mails de tes adresses. Les réponses de Jev sont gardées dans
`mailsort.db` : après un changement de seuil dans `labels.yaml`, relancer la commande ne rappelle
pas Jev et ne coûte rien.

```bash
uv run mailsort run --dry-run
```

La première fois, faute de jeton, le navigateur s'ouvre (on peut aussi le faire à part avec
`uv run mailsort auth`). Choisir le compte Gmail, puis sur l'écran « Google hasn't verified this
app » : Advanced → Go to mailsort (unsafe). C'est attendu : l'app est la tienne. Accepter le
droit de gérer les mails (`gmail.modify` : labels et lecture, sans suppression définitive).

Vérifier ensuite l'accès, en lecture seule :

```bash
uv run mailsort messages --limit 5
uv run mailsort explain <identifiant> --text-only
```

## Trier pour de vrai

```bash
uv run mailsort run                     # toute la boîte : nouveaux mails, labels modifiés, corrections
uv run mailsort run -q "newer_than:7d"  # un petit lot, pour tester
uv run mailsort run --csv               # écrit aussi run-….csv : mails modifiés, labels ajoutés et retirés
```

Le premier passage crée les labels Gmail (`01-Types/…`, `02-Actions/…`, `03-Domains/…`) avec leur couleur
et leur visibilité. Ensuite, chaque passage :

- renomme dans Gmail un label renommé dans `labels.yaml` (les mails le gardent) ; un label
  renommé à la main dans Gmail reprend le nom du fichier, un label supprimé à la main est recréé
  et reposé sur ses mails, sans que ce soit compté comme des corrections ;
- compare deux photos : celle de Gmail (des listes d'identifiants) et celle que la base a gardée
  au passage précédent. Seul l'état final compte : un geste fait puis défait entre deux
  passages n'est jamais vu. Si une liste échoue, le passage s'arrête sans rien conclure ;
- repère tes corrections : un label que tu retires d'un mail n'y est plus jamais reposé, un label
  que tu ajoutes y reste (`uv run mailsort corrections` les liste). Un geste défait à un passage
  suivant (retiré puis remis, ou l'inverse) efface la correction. Le texte nettoyé du mail
  corrigé (celui envoyé à Jev) est gardé en base, compressé ;
- retire ✉️ To Reply dès que tu as écrit dans le fil après ce mail (le retirer toi-même après
  avoir répondu n'est pas une correction). To Reply n'est jamais posé sur un mail de plus de
  14 jours, et un mail qui l'a le garde tant que tu n'as pas répondu ;
- ne trie jamais un mail envoyé depuis une de tes adresses (`MAILSORT_USER_EMAILS`, plus
  l'adresse du compte Gmail) et ne touche plus aux labels déjà posés dessus ;
- ne touche jamais à tes propres labels ni à un label qu'il n'a pas posé.

Avant chaque écriture dans Gmail, le programme enregistre son intention en base : si un passage
s'arrête entre les deux, le suivant vérifie ce que Gmail porte vraiment et ne prend jamais son
propre geste pour une correction.

Le bilan et les erreurs vont dans `logs/mailsort.log` (identifiants de mails seulement, jamais
leur contenu). Le journal tourne chaque semaine : au premier lancement d'une nouvelle semaine,
celui de la semaine précédente est compressé (`mailsort-2026-W48.log.gz`), et les 26 derniers
sont gardés (6 mois).

**Plafonds de coût** (section `limits` de `labels.yaml`). Chaque appel à Jev est compté en
dollars, par mois calendaire à l'heure de Paris. Au plus 2 000 mails sont envoyés à Jev par
passage, le reste attend le suivant. Les nouveaux mails passent toujours en premier, jusqu'à
3 fois le budget Jev du mois (5 $, soit 15 $) ; le travail de fond (nouvelle notation après un
changement de description, retri complet) s'arrête au budget et reprend le mois suivant. La
dépense du mois est écrite dans le journal à chaque passage.

**Limites de Gmail et pannes.** Le programme étale ses appels sous un budget d'unités de quota
par minute (`GMAIL_QUOTA_UNITS_PER_MINUTE`, 6 000 par défaut). Si Gmail demande quand même de
ralentir, renvoie une erreur serveur ou si le réseau coupe, l'appel est réessayé avec un délai
croissant (jusqu'à environ 2 minutes). Un mail qui échoue quand même est repris au passage
suivant. Si Jev ne répond pas (ou répond mal), le mail reste en attente, jamais en 🤔 To Review,
et le passage continue sans Jev après 5 échecs d'affilée : il reste réussi.

**Codes de sortie** d'un passage : 0 réussi ; 1 accès refusé (Gmail ou Jev) ; 2 interrompu
(arrêt demandé, Gmail indisponible, quota du jour épuisé, autre passage en cours) ; 3 base
illisible ou disque plein ; 4 configuration inutilisable. Si `labels.yaml` ne se charge plus, le
passage repart de la dernière configuration valide, gardée à côté de la base
(`labels.last-good.yaml`) ; sans elle, il s'arrête avec le code 4.

**Un seul passage à la fois.** Les commandes qui écrivent prennent le verrou `mailsort.db.lock`
et s'arrêtent si un passage tourne ; les commandes qui lisent ne le prennent pas et marchent
pendant un passage.

| Commande | Effet | Verrou |
| --- | --- | --- |
| `mailsort run` | Passage de tri (le timer du VPS le lance 3 fois par jour) | oui |
| `mailsort run --dry-run` | Passage à blanc : rien n'est écrit dans Gmail ni dans les décisions | oui (garde les réponses de Jev) |
| `mailsort resort --all` | Repose toutes les questions à Jev, en gardant tes corrections | oui |
| `mailsort eval [--compare "Label Gmail=id"]` | Compare le classement à un label Gmail existant, sans rien modifier | oui (garde les réponses de Jev) |
| `mailsort labels delete <id> --confirm` | Supprime de Gmail un label retiré de `labels.yaml` | oui |
| `mailsort status` | Dernier passage, dernière erreur, accès Gmail, dépense du mois, mails en attente, place prise, sauvegardes, alertes ouvertes (sans se connecter à Gmail) | non |
| `mailsort corrections` | Liste tes corrections par label, avec la probabilité donnée par Jev | non |
| `mailsort db backup [--keep N]` | Sauvegarde la base à chaud dans `backups/`, à côté d'elle (10 gardées) | non (voir « Sauvegardes ») |
| `mailsort labels check`, `messages`, `explain`, `classify`, `clean` | Lecture seule | non |

Sur le VPS : `site mailsort run --rm mailsort status`.

## Sauvegardes de la base

- **Avant chaque déploiement** : `vps-deploy` lance le service `migrate` de `deploy/compose.yml`,
  qui fait seulement `mailsort db backup`. La copie est faite à chaud (elle marche pendant un
  passage, sans prendre le verrou), vérifiée (`PRAGMA integrity_check`), rangée dans
  `/srv/mailsort/data/backups/` (droits 600) ; les 10 plus récentes sont gardées. Si elle
  échoue (code de sortie 3), la nouvelle version n'est pas adoptée.
- **Avant un changement de structure** : au premier passage d'une nouvelle version qui change la
  structure de la base, une sauvegarde nommée d'après l'ancienne structure
  (`mailsort-<date>-schema2.db`) est faite d'abord. Si elle échoue, la base n'est pas touchée.
- La sauvegarde ouvre la base en lecture seule et ne lit pas sa structure : elle marche aussi
  sur une base d'une version plus récente du programme, ce qui permet de revenir en arrière.
- Les sauvegardes contiennent les mêmes données que la base : elles restent sur le VPS, à côté
  d'elle.

## Image Docker (pour le VPS)

```bash
docker build -t mailsort .                     # construit l'image (aucun secret dedans)
docker run --rm mailsort labels check          # vérifie labels.yaml dans l'image
```

Sur le VPS, l'image est lancée par `deploy/compose.yml` (copié dans `/srv/mailsort/`), avec les
secrets dans `/srv/mailsort/.env` (modèle `deploy/.env.example`, droits 640, groupe `docker`) et les données dans
`/srv/mailsort/data/` (`token.json`, `mailsort.db`, `logs/`). Détail dans la spec v1 ([`documentation/`](documentation)),
section « Déploiement sur le VPS ».

## Surveillance du VPS

Sur le VPS, mailsort est surveillé par le gardien commun (`vps-monitor`, dépôt à part ; spec dans
[`documentation/`](documentation)). mailsort ne lui parle pas directement : il écrit un petit
fichier JSON par événement dans son **dossier de dépôt**, `/var/spool/vps-monitor/mailsort` sur
le VPS, monté sur `/monitor` dans le conteneur (`MAILSORT_MONITOR_DIR`). Le gardien relève ces
fichiers toutes les 30 minutes (à :10 et :40) et ne prévient sur le téléphone que des pannes :
mailsort n'envoie ni résumé ni information.

| Événement | Quand |
| --- | --- |
| Battement | À la fin de chaque vrai passage réussi, et seulement là (jamais pour un passage à blanc, `resort` ou une autre commande) |
| Alerte `gmail-auth` (urgente) | Gmail refuse l'accès ; résolue au prochain passage réussi |
| Alerte `jev-auth` (urgente) | Jev refuse la clé, ou crédit TypeSafe épuisé ; résolue au prochain passage réussi |
| Alerte `storage` (urgente) | Base illisible ou disque plein ; résolue au prochain passage réussi |
| Alerte `jev-hard-cap` (urgente) | Plafond de sécurité Jev du mois atteint (3 × le budget) ; résolue le mois suivant |
| Alerte `jev-down` (importante) | Aucun appel à Jev réussi pendant 3 passages d'affilée ; résolue dès que Jev répond |
| Alerte `config` (importante) | `labels.yaml` invalide (fichier et ligne) ; résolue dès qu'il se charge de nouveau |
| Alerte `jev-budget` (importante) | Budget Jev du mois atteint, travail de fond arrêté ; résolue le mois suivant |

Sans `MAILSORT_MONITOR_DIR`, ou si le dossier n'existe pas (sur le Mac), rien n'est écrit. Une
erreur d'écriture ne fait jamais échouer un passage : un passage raté se termine de toute façon
avec un code de sortie non nul, que le gardien voit. Le dossier doit exister avant le premier
passage (il est créé par l'installation de `vps-monitor`), sinon Docker le crée au nom de root
et le conteneur ne peut pas y écrire.

## Reconnecter Gmail (alerte `gmail-auth`)

La reconnexion ouvre un navigateur, que le VPS n'a pas : elle se fait sur le Mac, puis le jeton
est copié sur le VPS.

```bash
uv run mailsort auth                       # sur le Mac, dans ce dossier
scp token.json vps:/tmp/token.json         # depuis le Mac
```

Puis, sur le VPS :

```bash
sudo install -o 10001 -g 10001 -m 600 /tmp/token.json /srv/mailsort/data/token.json && rm /tmp/token.json
```

Le passage suivant résout l'alerte tout seul.
