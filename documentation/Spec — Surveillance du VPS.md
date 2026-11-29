# Spec — Surveillance du VPS

Nov 29, 2026 · @Alexis

Un seul système surveille tout ce qui tourne sur le VPS d'Alexis (sites, applications, tâches programmées, dont mailsort) et le prévient sur son téléphone. Il est fait pour tourner seul, sans intervention. Cette spec est écrite pour être développée telle quelle par Claude Code.

**Périmètre de départ : mailsort seulement.** Au lancement, le gardien ne surveille que mailsort. Il est conçu pour surveiller ensuite n'importe quel programme, site ou service du VPS en ajoutant une entrée dans `config.yaml`, sans toucher à son code.

**Rien ne sonne la nuit.** De 22h00 à 8h00, heure de Paris, aucune notification n'arrive sur le téléphone : ni celles du gardien, ni celles de healthchecks.io. Ce qui se passe la nuit est signalé au premier tour du gardien après 8h00, à 8h10.

**Un tour toutes les 30 minutes, au plus.** Le gardien fait un tour toutes les 30 minutes, à :10 et :40, et aucun contrôle ne tourne plus souvent ; certains ne tournent qu'une fois par jour. Les applications gardent leur propre rythme : mailsort passe toujours 3 fois par jour.

## Principe

1. **Le gardien** (`vps-guardian`) tourne sur le VPS toutes les 30 minutes. Il contrôle tout ce qui peut l'être de l'intérieur et envoie les alertes par **ntfy**.
2. **L'outil commun `notify`** applique les règles anti-bruit et parle à ntfy. C'est le seul endroit à modifier pour changer de canal un jour. Les applications lui parlent de deux façons :
   - un programme qui tourne directement sur le VPS utilise la commande `notify` ou la bibliothèque Python ;
   - une application Docker écrit de petits fichiers dans son **dossier de dépôt**, que le gardien relève à chaque tour.
3. **healthchecks.io** ne sert qu'à une chose : vérifier que le gardien est vivant. À la fin de chaque tour, le gardien lui envoie un signal. Si le signal manque, healthchecks.io prévient Alexis, par mail et par ntfy. C'est le seul cas qu'on ne peut pas gérer depuis le VPS : VPS éteint, réseau coupé ou gardien planté.

Règle de conception : **healthchecks.io uniquement pour le strict nécessaire**, c'est-à-dire ce qu'aucun programme du VPS ne peut signaler lui-même. Tout le reste passe par ntfy.

## Composants

| Composant | Où | Rôle | Ce qui le surveille |
| --- | --- | --- | --- |
| Gardien `vps-guardian` | VPS, timer systemd toutes les 30 minutes, à :10 et :40 | Contrôle services, tâches, sites, certificats, domaines, disque, mémoire ; relève les dossiers de dépôt | healthchecks.io |
| Outil `notify` | VPS : commande + bibliothèque Python | Envoie les messages, applique l'anti-bruit, garde l'état des alertes | Le gardien (file d'envoi en retard) |
| Dossiers de dépôt | VPS : `/var/spool/vps-monitor/<source>`, un par application Docker | Reçoivent les événements des conteneurs | Le gardien (fichiers invalides) |
| healthchecks.io | Extérieur, plan gratuit, **un seul contrôle** | Prévient si le gardien ne donne plus signe de vie, de 8h00 à 22h00 | — |
| ntfy | Serveur public `ntfy.sh` + application iPhone | Reçoit les messages sur le téléphone | — |

### Le gardien

- Programme Python, lancé par un timer systemd toutes les 30 minutes, à :10 et :40 (`OnCalendar=*-*-* *:10,40:00`), en mode `oneshot`.
- **Pourquoi :10 et :40** : mailsort passe à 8h30, 12h30 et 18h00. Le tour qui suit chaque passage (8h40, 12h40, 18h10) laisse 10 bonnes minutes au passage pour finir avant de relever ses événements. Un passage manqué est vu au premier tour après le délai de grâce (9h10, 13h10, 18h40).
- Un tour se déroule ainsi :
  1. prendre le verrou (`flock`) ; s'il est déjà pris, le tour s'arrête sans rien faire ;
  2. regarder l'heure de fin du tour précédent : si elle date de plus de 45 minutes (30 minutes et un quart d'heure de marge), signaler l'interruption (voir Robustesse) ;
  3. charger la configuration ; si elle est invalide, garder la dernière configuration valide (voir Robustesse) ;
  4. relever les dossiers de dépôt (section Intégration) ;
  5. lancer chaque contrôle, chacun avec son propre délai maximal, indépendamment des autres ;
  6. comparer chaque résultat à l'état précédent et appeler `notify` pour chaque changement (nouvelle alerte, rappel dû, résolution) ;
  7. renvoyer les messages en attente dans la file d'envoi ;
  8. écrire son propre bilan dans le journal ;
  9. envoyer le signal à healthchecks.io : « réussi », ou « échec » dans les cas prévus par la section Robustesse.
- Durée maximale d'un tour : 4 minutes (`TimeoutStartSec=240`).
- Le signal « réussi » veut dire « le gardien a fait son tour », pas « tout va bien » : les problèmes trouvés passent par ntfy.

### L'outil `notify`

- Une commande (`notify`) pour les scripts et les programmes non Python, et une bibliothèque Python (`vps_monitor`) avec les mêmes fonctions. Elles servent aux programmes qui tournent directement sur le VPS ; les applications Docker passent par leur dossier de dépôt.
- Il ne parle jamais directement à ntfy depuis l'application : il écrit le message dans l'état partagé (`/var/lib/vps-monitor/state.db`), applique les règles anti-bruit, puis tente l'envoi. Si ntfy ne répond pas, le message reste dans la file d'envoi et le gardien le renverra.
- Une application ne peut jamais échouer à cause de `notify` : toute erreur de `notify` est écrite dans son journal et ignorée.

### healthchecks.io

- Un seul contrôle, nommé `vps-gardien`, de type **Cron**, pour que rien ne sonne la nuit :
  - expression `10,40 8-21 * * *`, fuseau `Europe/Paris` : un signal est attendu à chaque tour de 8h10 à 21h40 ;
  - délai de grâce de 15 minutes (un tour peut durer jusqu'à 4 minutes) : healthchecks.io ne peut donc jamais déclarer le gardien muet après 21h55 ;
  - les signaux envoyés la nuit sont acceptés sans rien déclencher. Une panne de nuit qui dure encore est signalée à 8h25 ;
  - en journée, une panne du gardien est repérée entre 15 et 45 minutes après qu'elle survient.
- Notifications :
  - par mail à l'adresse principale d'Alexis ;
  - par l'intégration ntfy de healthchecks.io (ntfy.sh étant extérieur au VPS, elle marche même VPS éteint) : le sujet ntfy du gardien, priorité haute (4), **seulement pour « gardien muet »**. Le retour (« up ») n'est pas envoyé sur ntfy, car il peut arriver la nuit ; il reste dans le mail.
- Adresse de signal gardée dans `.env` (`HEALTHCHECKS_PING_URL`). Signal « réussi » : l'adresse telle quelle. Signal « échec » : l'adresse suivie de `/fail`, avec un court texte d'explication dans le corps de la requête.
- **Pas de signal « échec » pendant les heures calmes** : il déclencherait tout de suite une notification. De 22h00 à 8h00, le gardien envoie le signal « réussi » à la place, et garde l'échec pour son premier tour après 8h00 (8h10), si le problème dure encore.
- Appel avec un délai de 10 secondes et 3 nouvelles tentatives ; un échec d'appel n'arrête jamais le gardien.

### ntfy

- Serveur public `https://ntfy.sh` : un ntfy installé sur le VPS tomberait en même temps que lui.
- **Un seul sujet**, `NTFY_TOPIC` dans `.env`, qui reçoit tous les messages : alertes, rappels, « Résolu », informations et récapitulatifs. Son nom est une suite aléatoire de 32 caractères, pour que personne ne puisse le deviner. C'est Alexis qui le génère (règle des secrets : il ne passe jamais par un dépôt ni par Claude Code).
- **Pourquoi un seul** : l'application ntfy de l'iPhone ne permet pas de régler le son d'un sujet à part. Deux sujets n'apporteraient donc rien : tout arrive de la même façon. Ce qui distingue les messages, c'est leur titre, leur priorité et leur étiquette (section Niveaux). Le calme vient des règles anti-bruit et des heures calmes, pas d'un sujet silencieux.

- Le volume attendu est très faible (quelques messages par semaine). Vérifier tout de même les limites du serveur public à la mise en route, et les noter dans la documentation du dépôt.

## Contrôles du gardien

Chaque contrôle produit un état (OK ou en alerte) sous une **clé** unique, par exemple `site:umi.example.fr` ou `disk:/`. La clé sert à l'anti-bruit : une seule alerte par clé tant que le problème dure. Les seuils sont réglables dans la configuration.

| Contrôle | Fréquence | Comment | Déclenchement | Niveau | Résolu quand |
| --- | --- | --- | --- | --- | --- |
| **Services** | Chaque tour (30 min) | `systemctl show <unité> -p ActiveState,SubState,Result` pour chaque unité listée dans la config | Unité `failed`, ou inactive alors qu'elle doit tourner en continu | Urgent | L'unité est de nouveau `active` |
| **Tâches programmées** | Chaque tour (30 min) | Lecture du battement de l'application (section Intégration) : heure du dernier passage réussi | Un passage prévu est dépassé de plus que le délai de grâce sans nouveau battement | Urgent | Un nouveau battement arrive |
| **Tâche en échec** | Chaque tour (30 min) | `systemctl show <service> -p Result` : chaque exécution terminée depuis le tour précédent | Un passage s'est terminé en erreur (code de sortie non nul) | Urgent | Le passage suivant réussit |
| **Sites** | Chaque tour (30 min) | Requête `GET` sur l'adresse publique, délai 10 s, sans suivre plus de 5 redirections ; mot-clé attendu facultatif | Code hors 2xx/3xx, délai dépassé ou mot-clé absent, **confirmé par un second essai 60 secondes plus tard** dans le même tour | Urgent | Un tour OK |
| **DNS** | Chaque tour (30 min) | Enregistrements A et AAAA de chaque domaine de la config, obtenus par DNS-over-HTTPS (Cloudflare, puis Google en secours) et comparés aux IP attendues | Enregistrement absent ou différent des IP attendues, **confirmé par un second essai 60 secondes plus tard** dans le même tour | Urgent | Un tour correct |
| **Disque** | Chaque tour (30 min) | Occupation de chaque point de montage de la config (par défaut `/`) | Plus de 85 % : important ; plus de 95 % : urgent | Important / Urgent | Repassé sous 80 % |
| **Mémoire** | Chaque tour (30 min) | Mémoire disponible (`MemAvailable`) | Moins de 10 % à 2 tours de suite | Important | Plus de 15 % à 2 tours de suite |
| **Redémarrage du VPS** | Chaque tour (30 min) | Heure de démarrage du système, comparée à l'heure du tour précédent | Le VPS a redémarré depuis le tour précédent | Information | — (message unique) |
| **Certificats HTTPS** | 1 fois par jour | Date d'expiration du certificat de chaque site | Moins de 14 jours : important ; moins de 3 jours : urgent | Important / Urgent | Certificat renouvelé |
| **Expiration des domaines** | 1 fois par jour | Date d'expiration de chaque domaine, lue par RDAP | Moins de 14 jours : important ; moins de 3 jours : urgent | Important / Urgent | Domaine renouvelé |
| **Redémarrage nécessaire** | 1 fois par jour | Présence de `/var/run/reboot-required` | Présent depuis plus de 7 jours | Information, dans le récapitulatif | Fichier disparu |
| **Mises à jour de sécurité** | 1 fois par jour | Nombre de mises à jour de sécurité en attente | Au moins une | Information, dans le récapitulatif | Plus aucune |

Les contrôles quotidiens se font au premier tour après 8h00 (8h10). Le contrôle d'intégrité de `state.db` (section Robustesse) aussi.

**Précisions :**

- **Passage prévu d'une tâche.** La config donne les heures prévues et le délai de grâce, par exemple mailsort : `08:30, 12:30, 18:00` à l'heure de Paris, grâce 30 minutes. Au premier tour après 12h30 + 30 min (13h10), si le dernier battement est antérieur à 12h30, l'alerte part.
- **Premier démarrage d'une tâche.** Une tâche qui n'a encore jamais envoyé de battement n'est contrôlée que pour les passages prévus après le premier tour du gardien. Installer le gardien ne déclenche donc jamais d'alerte pour un passage d'avant son installation.
- **Second essai pour les sites et le DNS** : avec un tour toutes les 30 minutes, attendre deux tours ferait patienter une heure. Un échec est donc confirmé par un second essai 60 secondes plus tard, dans le même tour : une coupure de quelques secondes ne produit pas d'alerte. La résolution suit au premier tour correct : avec une demi-heure entre deux tours, des messages qui alternent ne sont pas à craindre.
- **Redémarrage du VPS** : comparer l'heure de démarrage du système à celle du tour précédent voit chaque redémarrage, même entre deux tours espacés d'une demi-heure.
- **DNS injoignable.** Si aucun des deux serveurs DNS-over-HTTPS ne répond, ce n'est pas une alerte DNS : c'est une panne du contrôle lui-même (`guardian-check:dns`, voir plus bas).
- **Limite connue** : les sites sont testés depuis le VPS. Les contrôles DNS et d'expiration des domaines voient une adresse fausse ou un domaine qui expire. Restent invisibles : le filtrage en entrée (pare-feu `ufw`, pare-feu OVH) et les pannes de réseau partielles, qui laissent un site joignable de l'intérieur mais pas de l'extérieur. Une sonde extérieure est prévue plus tard (Mise en route, étape 8).
- **Un contrôle qui plante** (exception, délai dépassé) ne bloque pas les autres. Il produit sa propre alerte de niveau important, clé `guardian-check:<nom>`, et le gardien continue.
- **Une seule alerte par panne de tâche.** Le gardien distingue trois cas grâce à systemd (`ExecMainStartTimestamp`, `ExecMainExitTimestamp`, `Result`) et à l'heure d'origine des événements de l'application : le passage n'a pas eu lieu (alerte « passage manqué ») ; il a eu lieu et a échoué alors que l'application a déjà envoyé sa propre alerte pendant ce passage (le gardien n'ajoute rien) ; il a échoué sans alerte de l'application (alerte « tâche en échec »). Un passage qui a échoué n'est jamais signalé en plus comme passage manqué. Une tâche en cours (`ActiveState=activating`) n'est jamais un passage manqué. Une même exécution ratée ne produit qu'une alerte, même si elle est vue sur plusieurs tours.
- **Heures prévues et timer.** `vps-monitor check-config` compare les heures prévues d'une tâche avec le timer systemd de son service, et signale toute différence.

## Niveaux, anti-bruit et format des messages

### Niveaux

| Niveau | Sens | Priorité ntfy | Étiquette (`Tags`) |
| --- | --- | --- | --- |
| `urgent` | Quelque chose est arrêté ou va casser | 4 (high) | `rotating_light` |
| `important` | À regarder dans la journée | 4 (high) | `warning` |
| `info` | Pour information, rien à faire | 1 (min) | `information_source` |
| `report` | Récapitulatif | 1 (min) | `bar_chart` |
| Résolution | Un problème a disparu | 1 (min) | `white_check_mark` |

Tous les niveaux partent sur le même sujet, avec **deux priorités seulement** : **4 pour tout ce qui demande une action** (alertes urgentes et importantes, rappels, regroupements d'alertes, « N alertes supplémentaires ») et **1 pour tout le reste** (récapitulatifs, « Résolu », informations, dont `guardian:gap`). Un message groupé (regroupement d'alertes, envoi de 8h10) prend la priorité 4 s'il contient au moins une alerte encore en cours, et 1 sinon : une alerte apparue puis résolue pendant la nuit compte comme un « Résolu ». L'étiquette donne l'emoji affiché devant le titre : c'est ce qui permet de distinguer d'un coup d'œil un urgent d'un important, ou une alerte d'un « Résolu ».

### Règles anti-bruit

Elles s'appliquent à tous les messages, quelle que soit leur origine : contrôles du gardien, commande `notify`, bibliothèque Python ou dossiers de dépôt.

1. **Une seule alerte par clé.** Un message part quand une clé passe de OK à en alerte. Tant qu'elle reste en alerte, rien de plus, sauf les cas suivants.
2. **Changement de niveau.** Si une alerte passe d'important à urgent (disque à 96 %), un nouveau message part tout de suite.
3. **Rappel quotidien.** Si une clé est toujours en alerte 24 heures après son dernier message, un rappel part. Jamais plus d'un rappel par jour et par clé.
4. **Résolution.** Quand la clé repasse OK, un message « Résolu » part, avec la durée du problème.
5. **Regroupement.** Si 3 nouvelles alertes ou plus apparaissent dans le même tour (typiquement après un redémarrage), elles partent en un seul message qui les liste, au niveau de la plus grave.
6. **Débit maximal.** Au plus 10 alertes (urgentes ou importantes) par heure. Au-delà, un seul message « N alertes supplémentaires, voir `vps-monitor alerts` », puis plus rien jusqu'à l'heure suivante.
7. **Heures calmes** (22h00 – 08h00, heure de Paris) : **aucun message ne part, même urgent.** Les messages sont retenus et partent au premier tour après 8h00 (8h10), regroupés en un seul message, les urgents en premier. Une alerte apparue puis résolue pendant la nuit est quand même signalée à ce moment, avec sa durée. healthchecks.io est réglé pour ne rien envoyer non plus la nuit (section healthchecks.io).
8. **Silence pour maintenance.** `vps-monitor silence <clé ou source> <durée>` suspend les messages concernés, par exemple pendant un déploiement. Silencer une source fait taire toutes ses clés : celles de ses événements (`<source>:<clé>`) et celles des contrôles du gardien sur les entrées de la configuration qui portent cette source (`site:…`, `service:…`, `dns:…`, tâche). À la fin du silence, une clé encore en alerte envoie son message normalement.

### Format d'un message

- **Titre** : `[source] résumé court`, par exemple `[mailsort] Accès Gmail perdu`.
- **Corps**, en français, en 4 lignes au plus :
  1. ce qui se passe, et depuis quand (heure de Paris) ;
  2. la conséquence ;
  3. ce qu'il faut faire, avec la commande exacte si une commande existe ;
  4. la clé, pour `vps-monitor silence`.
- Exemple :

```text
Titre : [mailsort] Accès Gmail perdu
Le jeton Google a été révoqué (passage de 12h30).
Le tri est arrêté : aucun mail n'est traité.
À faire : `mailsort auth` sur le Mac, puis copier token.json sur le VPS (README de mailsort).
Clé : mailsort:gmail-auth
```

- Envoi : `POST` sur `https://ntfy.sh/<sujet>` avec les en-têtes `Title`, `Priority`, `Tags`, délai 10 secondes. Un message plus long que ce qu'accepte ntfy (4 096 octets) est coupé proprement.

## Intégration des applications

Toute application du VPS s'intègre avec les mêmes 5 gestes. Seule la façon de les envoyer change :

- **un programme qui tourne directement sur le VPS** utilise la commande `notify` ou la bibliothèque Python ;
- **une application Docker** écrit un fichier par geste dans son dossier de dépôt. Elle n'a besoin ni de la bibliothèque, ni de `state.db`, ni de `.env`.

### Les gestes

| Geste | Commande | Fonction Python | Quand |
| --- | --- | --- | --- |
| Battement | `notify heartbeat --source <app> [--duration <s>]` | `heartbeat(source, duration=None)` | À la fin de chaque passage **réussi**, et seulement là |
| Alerte | `notify alert --source <app> --key <clé> --level urgent\|important --title "…" --body "…" [--until-success]` | `alert(source, key, level, title, body, until_success=False)` | Dès qu'un problème est constaté ; peut être rappelée à chaque passage, l'anti-bruit s'en charge |
| Résolution | `notify resolve --source <app> --key <clé>` | `resolve(source, key)` | Quand le problème a disparu |
| Résumé | `notify summary --source <app> [--period week\|month] --text "…"` | `summary(source, text, period="week")` | À chaque passage ou au moins une fois par semaine ; remplace le résumé précédent de la même période |
| Information | `notify info --source <app> --title "…" --body "…"` | `info(source, title, body)` | Message ponctuel sans suivi, de niveau `info` |

### Applications Docker : le dossier de dépôt

- **Le dossier** : `/var/spool/vps-monitor/<source>` sur le VPS, monté dans le conteneur (par exemple sur `/monitor`).
  - Propriétaire : l'utilisateur du conteneur (son UID) ; groupe `vpsmon` ; droits `2770`. Le conteneur peut écrire, le gardien peut lire et effacer, personne d'autre n'y a accès.
  - Il est créé par `install.sh` pour chaque entrée de `config.yaml` qui porte `spool: {owner_uid: <UID>}`.
  - Il doit exister avant le premier lancement du conteneur : sinon Docker le crée lui-même, au nom de root, et le conteneur ne peut pas y écrire.
- **Format v1 d'un fichier** : un objet JSON par fichier.

| Champ | Pour | Valeur |
| --- | --- | --- |
| `v` | Tous | `1` |
| `ts` | Tous | Heure du geste, en UTC, ISO 8601 avec `Z` (`2026-11-29T11:30:12Z`) |
| `type` | Tous | `heartbeat`, `alert`, `resolve`, `summary` ou `info` |
| `duration` | `heartbeat` | Durée du passage en secondes (facultatif) |
| `key`, `level`, `title`, `body`, `until_success` | `alert` | Comme le geste Alerte |
| `key` | `resolve` | Clé à résoudre |
| `text`, `period` | `summary` | Texte du résumé ; `week` ou `month` |
| `title`, `body` | `info` | Comme le geste Information |

```json
{"v": 1, "ts": "2026-11-29T11:30:12Z", "type": "alert", "key": "gmail-auth", "level": "urgent",
 "title": "Accès Gmail perdu", "body": "…", "until_success": true}
```

- **Écriture** :
  - atomique : le fichier est écrit sous un nom caché (commençant par un point) dans le même dossier, puis renommé ;
  - nom unique, fait de l'heure et d'un suffixe aléatoire, pour que deux gestes rapprochés ne s'écrasent pas ;
  - droits finaux `0640` ;
  - au plus 16 Ko par fichier ; `title` au plus 100 caractères, `body` et `text` au plus 2 000 caractères ;
  - une erreur d'écriture n'arrête jamais l'application : elle est écrite dans son journal et ignorée.
- **Relève par le gardien**, au début de chaque tour, avant les contrôles. Un événement déposé part donc au tour suivant, au plus 30 minutes plus tard (10 minutes après chaque passage de mailsort, grâce aux tours de :10 et :40) :
  - les fichiers sont lus dans l'ordre de `ts` ; les fichiers cachés (écritures en cours) sont ignorés ;
  - chaque événement est enregistré avec son heure d'origine (`ts`), puis le fichier est effacé ;
  - la source est celle du dossier : un fichier dont le champ `source` désigne une autre application est refusé ;
  - un fichier invalide (JSON illisible, champ manquant, version inconnue, trop gros, source usurpée) est déplacé dans `rejected/` et produit l'alerte important `guardian:spool:<source>`. Les fichiers de `rejected/` sont effacés au bout de 30 jours.
- Le format est documenté dans le dépôt (`doc/integration.md`) : c'est le contrat des applications.

### Règles pour les applications

- **Clés** : courtes et stables, par exemple `gmail-auth` ou `jev-down`. La clé complète est `<source>:<clé>`.
- **Source** : le nom du site sur la plateforme (le dossier `/srv/<site>`), pour que le silence posé par `vps-deploy` pendant un déploiement vise la bonne application. Pour mailsort : `mailsort`. Dans `config.yaml`, les entrées `sites`, `services` et `domains` peuvent porter le même champ `source` (par défaut `vps`) : un déploiement fait alors taire aussi les contrôles du gardien sur ce site.
- **`until_success`** : l'alerte est résolue automatiquement au prochain battement. Utile pour les erreurs qui empêchent un passage de réussir.
- **Code de sortie** : un passage raté se termine avec un code non nul, pour que systemd le marque en échec et que le gardien le voie, même si l'application n'a pas pu envoyer son alerte.
- **Résumé** : 10 lignes au plus, en français, en Markdown simple. Il alimente les récapitulatifs.
- **Jamais bloquant** : `notify` rend la main en moins de 5 secondes et n'échoue jamais. Pour tenir ce délai, il attend au plus 2 secondes la base et 2,5 secondes ntfy ; un message qui n'est pas parti reste dans la file, et le gardien le renvoie avec ses propres délais (5 s pour la base, 10 s pour ntfy) ; l'écriture d'un fichier de dépôt est locale et immédiate. En cas de problème, l'application l'écrit dans son journal et continue.
- **Déclaration** : chaque application surveillée est déclarée dans `config.yaml` (section Installation) : unités systemd, heures de passage, sites, dossier de dépôt.

**Stockage.** Tout passe par une base SQLite partagée, `/var/lib/vps-monitor/state.db`, en mode WAL avec un délai d'attente de 5 secondes. Tables : `alerts` (clé, niveau, état, début, dernier message, dernier rappel, silence jusqu'à), `outbox` (messages en attente d'envoi), `heartbeats` (source, dernier passage réussi, durée), `summaries` (source, période, texte, date), `log` (historique des messages envoyés). Les événements des dossiers de dépôt y sont enregistrés par le gardien, avec leur heure d'origine.

**Exemple : mailsort.** Application Docker, branchée par son dossier de dépôt. Ses événements, leurs niveaux et ses clés sont décrits dans la [Spec v2.1 — corrections et gestion des erreurs](Spec%20v2.1%20%E2%80%94%20corrections%20et%20gestion%20des%20erreurs.md).

## Récapitulatifs hebdomadaire et mensuel

Deux récapitulatifs partent sur le sujet ntfy, au niveau `report`, pour voir que tout va bien sans ouvrir aucun journal :

- **chaque dimanche à 10h00**, heure de Paris (timer `vps-weekly-report.timer`) : la semaine écoulée ;
- **le dernier jour de chaque mois à 10h00** (timer `vps-monthly-report.timer`) : le mois écoulé. Si ce jour tombe un dimanche, seul le récapitulatif mensuel part, et il reprend aussi la semaine.

Ci-dessous, le contenu du récapitulatif hebdomadaire ; le mensuel suit le même plan sur le mois.

**Contenu, dans l'ordre :**

1. **État général** en une ligne : « Tout va bien » ou « N alertes en cours ».
2. **Alertes de la semaine** : ouvertes, résolues, encore en cours, avec leur durée, interruptions du gardien comprises.
3. **VPS** : durée de fonctionnement, occupation du disque, mémoire moyenne, mises à jour de sécurité en attente, redémarrage nécessaire.
4. **Sites et domaines** : disponibilité de la semaine en pourcentage, date d'expiration du certificat le plus proche, et date d'expiration du domaine le plus proche.
5. **Applications** : le dernier résumé de chacune, et l'heure de son dernier passage réussi.

**Exemple :**

```text
Titre : [VPS] Récapitulatif du 6 décembre
Tout va bien.
Alertes : 1 ouverte et résolue (site umi, 15 min, mardi).
VPS : en marche depuis 23 jours · disque 41 % · mémoire 38 % · 2 mises à jour de sécurité en attente.
Sites : 99,9 % · prochain certificat à renouveler le 2 février · prochain domaine le 14 juin.
mailsort (dernier passage : dimanche 8h30) :
  212 mails triés · 9 corrections · 1 description ajustée par Claude · dépense du mois : 0,82 $
```

Si le message dépasse la taille acceptée par ntfy, il est coupé et se termine par « suite : `vps-monitor report --now` ».

**Ce que le mensuel ajoute :**

- le nombre d'alertes du mois par application, et leur durée totale ;
- la disponibilité du mois de chaque site et de chaque tâche (passages réussis sur passages prévus) ;
- l'évolution de l'occupation du disque sur le mois ;
- pour chaque application, son résumé du mois. Une application peut fournir un résumé mensuel distinct (geste Résumé avec la période `month`) ; à défaut, son dernier résumé est repris. Pour mailsort : mails triés, corrections, changements faits par Claude et dépense totale du mois.

## Robustesse du gardien

Le gardien surveille tout le reste : il doit donc être le programme le plus simple et le plus solide du VPS.

- **Python standard** (`sqlite3`, `urllib`, `ssl`, `socket`, `subprocess`), **plus le paquet système `python3-yaml`** pour lire la configuration : aucune bibliothèque installée par `pip`, qu'une mise à jour du système pourrait casser. Compatible avec Python 3.12 et plus.
- **Heures** : enregistrées en UTC, affichées à l'heure de Paris (`Europe/Paris`), heures d'été et d'hiver comprises.
- **Droits** : plusieurs comptes écrivent dans `/var/lib/vps-monitor` (`vpsmon` pour le gardien, `alexis` et `deploy` avec les commandes). Chaque commande fixe le masque de droits `007` au démarrage, pour que `state.db`, ses fichiers `-wal` et `-shm` et les journaux restent modifiables par le groupe `vpsmon`.
- **Secrets** : sous systemd, `.env` arrive par `EnvironmentFile`. Lancée à la main, une commande lit elle-même `/etc/vps-monitor/.env` ; s'il est illisible, `status`, `alerts`, `silence` et `unsilence` marchent quand même.
- **Journal** : `/var/log/vps-monitor/guardian.log`, rotation avec `logrotate` (un fichier par semaine, compressé, gardé 26 semaines).

| Situation | Ce que fait le gardien | Signal healthchecks.io |
| --- | --- | --- |
| Un contrôle plante ou dépasse son délai | Les autres contrôles continuent ; alerte important `guardian-check:<nom>` | Réussi |
| Fichier de dépôt invalide | Déplacé dans `rejected/` ; alerte important `guardian:spool:<source>` | Réussi |
| Gardien interrompu (le tour précédent date de plus de 45 minutes : VPS éteint, redémarrage long, timer arrêté) | Message d'information `guardian:gap` « Le gardien n'a pas tourné de X à Y », retenu jusqu'au premier tour après 8h00 s'il survient la nuit. C'est ce qui signale une panne de nuit réparée avant le matin. Un redémarrage normal (quelques minutes) ne déclenche rien | Réussi |
| Configuration invalide (YAML cassé, valeur impossible) | Continue avec la dernière configuration valide, copiée à chaque chargement réussi dans `/var/lib/vps-monitor/config.last-good.yaml` ; alerte important `guardian:config` avec le fichier et la ligne en cause | Réussi |
| Aucune configuration valide (premier démarrage raté) | Envoie directement un message ntfy si possible (hors heures calmes) | **Échec**, avec l'explication |
| ntfy injoignable | Les messages restent dans la file `outbox` et sont renvoyés à chaque tour, regroupés au retour de ntfy | **Échec** dès qu'un message urgent n'a pas pu partir à 2 tours de suite (un message retenu par les heures calmes ne compte pas) : Alexis reçoit le mail de healthchecks.io avec le texte « ntfy injoignable, N messages en attente » |
| Base `state.db` illisible | Renommée en `state.db.corrupt-<date>`, nouvelle base créée, alerte urgent `guardian:state-reset` ; contrôle d'intégrité (`PRAGMA integrity_check`) une fois par jour | Réussi |
| Disque plein (la base ne peut plus écrire) | Envoi direct à ntfy sans passer par la file (hors heures calmes) | **Échec**, avec l'explication |
| Tour précédent interrompu (arrêté par le délai de 4 minutes) | Détecté au début du tour suivant grâce à l'heure de début et de fin du dernier tour, gardées en base ; après 3 tours interrompus de suite, alerte important `guardian:slow` | Réussi |
| `.env` absent ou incomplet | Aucun envoi possible | Aucun : healthchecks.io préviendra tout seul, faute de signal (de 8h00 à 22h00) |
| healthchecks.io injoignable | Ignoré | — (si ça dure, healthchecks.io préviendra de lui-même) |
| Gardien planté, VPS éteint, réseau coupé | — | Aucun signal : mail et notification de healthchecks.io 15 minutes après le premier tour manqué (entre 15 et 45 minutes après la panne), ou à 8h25 si la panne a commencé la nuit |

**Règle générale** : le signal « échec » n'est envoyé que lorsque ntfy ne peut pas faire son travail, et jamais pendant les heures calmes : de 22h00 à 8h00, le gardien envoie « réussi » à la place et garde l'échec pour son premier tour après 8h00 (8h10), si le problème dure encore. C'est ce qui permet de garder healthchecks.io pour le strict nécessaire, sans qu'il sonne la nuit.

## Installation

Le système vit dans son propre dépôt Git **privé**, `vps-monitor`, séparé de mailsort. Il se déploie à la main, comme `vps-platform` : `git pull` puis `sudo ./install.sh`.

### Fichiers

| Chemin | Contenu | Propriétaire et droits |
| --- | --- | --- |
| `/opt/vps-monitor/` | Code (clone du dépôt, mis à jour par `git pull`, avec une clé de déploiement en lecture seule) | `alexis:alexis`, lecture pour tous |
| `/usr/local/bin/notify`, `/usr/local/bin/vps-monitor` | Commandes (liens vers le code) | `root:root` |
| `/etc/vps-monitor/` | Configuration et secrets | `root:vpsmon`, 750 |
| `/etc/vps-monitor/config.yaml` | Configuration (dans le dépôt, copiée par `install.sh` après vérification) | `root:vpsmon`, 640 |
| `/etc/vps-monitor/.env` | Adresse healthchecks.io et sujet ntfy (jamais dans le dépôt) | `root:vpsmon`, 640 : lisible par les comptes du groupe, modifiable par Alexis avec `sudo` |
| `/var/lib/vps-monitor/` | `state.db`, `config.last-good.yaml` | `vpsmon:vpsmon`, 2770 (les fichiers créés gardent le groupe) |
| `/var/log/vps-monitor/` | Journaux | `vpsmon:vpsmon`, 2770 |
| `/var/spool/vps-monitor/` | Dossiers de dépôt des applications Docker | `root:vpsmon`, 755 |
| `/var/spool/vps-monitor/<source>/` | Dossier de dépôt d'une application | UID du conteneur, groupe `vpsmon`, 2770 |

- Un utilisateur système `vpsmon` (sans shell ni dossier personnel) fait tourner le gardien. Il n'a pas besoin des droits administrateur : `systemctl show` et les fichiers lus fonctionnent sans.
- Les comptes de la liste `members` de la configuration sont **ajoutés au groupe `vpsmon`** : `alexis` pour les commandes, `deploy` pour que `vps-deploy` puisse poser un silence pendant les déploiements. Un ajout au groupe ne vaut qu'à la connexion suivante.
- Un programme qui tourne directement sur le VPS tourne avec son propre utilisateur, ajouté à `members`, et installe la bibliothèque Python dans son environnement : `pip install /opt/vps-monitor`. Une application Docker n'a besoin que de son dossier de dépôt.

### `install.sh`

Lancé par `cd /opt/vps-monitor && sudo ./install.sh`, pour la première installation comme pour chaque mise à jour.

- Idempotent : on peut le relancer autant de fois qu'on veut. N'écrase jamais un secret.
- N'appelle pas `git` : le dépôt appartient à `alexis` et le script tourne en root.
- Crée le groupe et l'utilisateur `vpsmon`, et ajoute les comptes de `members` au groupe.
- Crée les dossiers du tableau ci-dessus avec leurs droits, dont un dossier de dépôt par entrée qui porte `spool`.
- Copie `config/.env.example` vers `/etc/vps-monitor/.env` seulement s'il n'existe pas, et le signale.
- Vérifie `config/config.yaml` avec `vps-monitor check-config` **avant** de le copier dans `/etc/vps-monitor/` ; s'il est invalide, ne copie rien et s'arrête avec un message clair.
- Installe les liens des commandes, les unités systemd et `/etc/logrotate.d/vps-monitor`, puis lance `systemctl daemon-reload`.
- **N'active pas** les timers : c'est une étape à part, faite à la mise en route.
- Affiche à la fin ce qu'il reste à faire (remplir `.env`, se reconnecter pour les groupes, activer les timers).

### Unités systemd

```ini
# /etc/systemd/system/vps-guardian.service
[Unit]
Description=Gardien du VPS

[Service]
Type=oneshot
User=vpsmon
Group=vpsmon
EnvironmentFile=/etc/vps-monitor/.env
ExecStart=/usr/local/bin/vps-monitor guard
TimeoutStartSec=240
Nice=10

# /etc/systemd/system/vps-guardian.timer
[Timer]
# Toutes les 30 minutes, à :10 et :40 (voir « Le gardien »)
OnCalendar=*-*-* *:10,40:00
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target

# /etc/systemd/system/vps-weekly-report.service : même modèle, ExecStart=/usr/local/bin/vps-monitor report --weekly
# /etc/systemd/system/vps-weekly-report.timer
[Timer]
OnCalendar=Sun *-*-* 10:00:00 Europe/Paris
Persistent=true

[Install]
WantedBy=timers.target

# /etc/systemd/system/vps-monthly-report.service : même modèle, ExecStart=/usr/local/bin/vps-monitor report --monthly
# /etc/systemd/system/vps-monthly-report.timer
[Timer]
# ~01 = dernier jour du mois
OnCalendar=*-*~01 10:00:00 Europe/Paris
Persistent=true

[Install]
WantedBy=timers.target
```

### Configuration

```yaml
# /etc/vps-monitor/config.yaml
timezone: Europe/Paris
quiet_hours: {start: "22:00", end: "08:00", applies_to: all}   # même les urgents
max_alerts_per_hour: 10
reminder_after_hours: 24
weekly_report: {day: sunday, time: "10:00"}
monthly_report: {day: last, time: "10:00"}

# Comptes ajoutés au groupe vpsmon par install.sh
members: [alexis, deploy]

thresholds:
  disk: {mounts: ["/"], important_pct: 85, urgent_pct: 95, resolve_below_pct: 80}
  memory: {important_below_pct: 10, resolve_above_pct: 15, consecutive_rounds: 2}
  certificates: {important_days: 14, urgent_days: 3}
  sites: {retry_after_s: 60, timeout_s: 10}
  dns: {retry_after_s: 60}
  domains: {important_days: 14, urgent_days: 3}
  guardian_gap_minutes: 45

# Les contrôles quotidiens (certificats, domaines, redémarrage nécessaire, mises à jour,
# intégrité de state.db) se font au premier tour après cette heure.
daily_checks_after: "08:00"

# Au départ : mailsort seulement. Ajouter une entrée suffit pour surveiller autre chose.
# Chaque entrée de services, sites et domains peut porter « source: <nom du site> » (par défaut : vps),
# pour que le silence posé par vps-deploy pendant un déploiement fasse aussi taire ses contrôles.
services: []           # unités qui doivent tourner en continu, ex. - unit: nginx.service

jobs:                  # tâches programmées, avec battement
  - source: mailsort
    service: mailsort.service
    schedule: ["08:30", "12:30", "18:00"]
    grace: 30m
    spool: {owner_uid: 10001}   # application Docker : dossier de dépôt /var/spool/vps-monitor/mailsort

sites: []              # ex. - url: https://exemple.fr
                       #       keyword: "texte attendu"   (facultatif)

domains: []            # ex. - name: exemple.fr
                       #       expect: ["192.0.2.10", "2001:db8::10"]
```

Le disque, la mémoire, le redémarrage et les mises à jour du VPS sont toujours contrôlés. Pour surveiller un nouveau programme, il suffit d'ajouter une entrée dans `services`, `jobs`, `sites` ou `domains`, puis de lancer `vps-monitor check-config` : aucun changement de code. Une application Docker qui envoie ses propres événements reçoit en plus `spool: {owner_uid: <UID du conteneur>}`.

### Secrets

```ini
# /etc/vps-monitor/.env
HEALTHCHECKS_PING_URL=https://hc-ping.com/<identifiant>
NTFY_SERVER=https://ntfy.sh
NTFY_TOPIC=<32 caractères aléatoires>
```

Le dépôt ne contient que `config/.env.example`, avec des valeurs vides. Alexis remplit le vrai fichier sur le VPS, et en garde une copie dans son gestionnaire de mots de passe.

### Rotation des journaux

`su vpsmon vpsmon` est nécessaire : logrotate refuse de travailler dans un dossier modifiable par un autre groupe que root. `0660` garde le journal modifiable par le groupe, comme le reste (masque `007`).

```text
# /etc/logrotate.d/vps-monitor
/var/log/vps-monitor/*.log {
    weekly
    rotate 26
    compress
    delaycompress
    missingok
    notifempty
    su vpsmon vpsmon
    create 0660 vpsmon vpsmon
}
```

## Commandes

Toutes se lancent sur le VPS. Alexis peut demander à Claude Code de les lancer pour lui.

| Commande | Effet |
| --- | --- |
| `vps-monitor status` | État général : alertes en cours, silences, dernier tour du gardien, dernier battement de chaque tâche, messages en attente d'envoi |
| `vps-monitor alerts [--history]` | Alertes en cours ; avec `--history`, celles des 30 derniers jours |
| `vps-monitor silence <clé ou source> <durée>` | Suspend les messages concernés (par exemple `silence mailsort 30m` pendant un déploiement) |
| `vps-monitor unsilence <clé ou source>` | Annule un silence |
| `vps-monitor report --now` | Envoie le récapitulatif de la semaine tout de suite ; avec --monthly, celui du mois |
| `vps-monitor test [--ntfy \| --healthchecks-fail]` | Envoie un vrai message de test : sur le sujet ntfy, ou un signal « échec » à healthchecks.io |
| `vps-monitor check-config [chemin]` | Vérifie une configuration (par défaut `/etc/vps-monitor/config.yaml`) sans rien lancer, et compare les heures de chaque tâche avec le timer de son service ; utilisée par `install.sh` avant de remplacer la configuration |
| `vps-monitor guard` | Un tour du gardien (lancé par le timer, rarement à la main) |

**Au déploiement d'une application**, `vps-deploy` (dépôt `vps-platform`) lance `vps-monitor silence <site> 30m` juste après avoir pris son verrou, puis `vps-monitor unsilence <site>` à la fin, quelle qu'en soit l'issue. Ces appels ne peuvent jamais faire échouer un déploiement, et n'ont aucun effet si `vps-monitor` n'est pas installé.

## Mise en route pas à pas

Le détail des commandes est dans `doc/installation.md` du dépôt `vps-monitor`.

| Étape | Qui | Quoi |
| --- | --- | --- |
| 1. Configuration | Claude Code | Au départ, seul mailsort est surveillé : `config.yaml` tel qu'il est écrit plus haut. Les autres programmes, sites et services du VPS seront ajoutés plus tard, à l'étape 8. |
| 2. healthchecks.io | Alexis | Créer un compte gratuit, ajouter un contrôle `vps-gardien` de type Cron (`10,40 8-21 * * *`, `Europe/Paris`, grâce 15 minutes), vérifier que les mails partent, ajouter l'intégration ntfy (le sujet du gardien, « down » seulement), puis ranger l'adresse de signal dans son gestionnaire de mots de passe. |
| 3. ntfy | Alexis | Générer lui-même le nom du sujet, installer l'application ntfy sur son iPhone et s'abonner à ce sujet. |
| 4. Développement | Claude Code | Écrire le gardien, `notify`, la bibliothèque, la relève des dossiers de dépôt et `install.sh`, avec des tests : règles anti-bruit, heures de passage prévues (passages à l'heure d'été et d'hiver compris), heures calmes, dossiers de dépôt, contrôle DNS, chaque ligne du tableau Robustesse. Écrire `doc/installation.md`. |
| 5. Déploiement | Alexis | Cloner le dépôt dans `/opt/vps-monitor`, lancer `sudo ./install.sh`, remplir `.env`, se reconnecter pour le groupe `vpsmon`, lancer `vps-monitor check-config`. Les timers ne sont activés qu'après le premier battement de mailsort (étape 7). |
| 6. Essais | Alexis + Claude Code | En journée : `vps-monitor test --ntfy` (notification reçue ?), `vps-monitor test --healthchecks-fail` (mail et notification reçus ?), puis arrêter le timer du gardien juste après un tour, avant 21h00, attendre que healthchecks.io prévienne (environ 45 minutes), et relancer un tour à la main pour voir le retour et le message d'interruption. |
| 7. mailsort | Claude Code + Alexis | Brancher mailsort selon la Spec v2.1, par son dossier de dépôt : battement, alertes, résumé, code de sortie. Faire un premier passage, vérifier que le gardien relève le battement, puis activer les timers. |
| 8. Autres applications | Claude Code | Les déclarer dans `config.yaml` au fil de l'eau (sites, services, domaines), donner un dossier de dépôt aux applications Docker qui ont des erreurs propres à signaler, et choisir une sonde extérieure pour le filtrage en entrée. |

## Questions ouvertes

Aucune : tout est tranché.

- [x] **Périmètre** : mailsort seulement au départ, d'autres programmes ajoutés par simple configuration.
- [x] **Récapitulatifs** : chaque dimanche à 10h00, et le dernier jour du mois à 10h00.
- [x] **Heures calmes** : de 22h00 à 8h00, pour tous les messages, même urgents.
- [x] **Nuit** : rien ne sonne, healthchecks.io compris (contrôle Cron, aucun signal « échec » la nuit, interruptions signalées à 8h10).
- [x] **Rythme** : un tour du gardien toutes les 30 minutes, à :10 et :40 ; aucun contrôle plus fréquent, certains une fois par jour. mailsort garde ses 3 passages par jour.
- [x] **ntfy** : un seul sujet pour tous les messages, l'application iPhone ne permettant pas de régler le son d'un sujet à part.
- [x] **Applications Docker** : dossier de dépôt par application, relevé par le gardien (format v1).
- [x] **Contrôles extérieurs** : DNS et expiration des domaines vérifiés depuis le VPS ; sonde extérieure reportée à l'étape 8.
