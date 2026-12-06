# NEVO news bot

Publie automatiquement dans `#news-marchés` (Discord) :

| Quand (heure de Paris) | Post |
|---|---|
| Lun-ven 8h00 | Récap de la veille : Nasdaq, S&P 500, Or, Bitcoin + pourquoi ça a bougé |
| Lun-ven 8h30 | Agenda du jour : annonces importantes |
| Samedi 9h00 | Bilan de la semaine |
| Dimanche 19h00 | La semaine à venir |
| Toutes les heures | Prix en direct (`#prix-en-direct`, webhook séparé `DISCORD_WEBHOOK_PRIX`) : un seul message mis à jour |
| Tous les jours 18h00 | Mot du jour (`#le-mot-du-jour`, webhook séparé `DISCORD_WEBHOOK_MOT`) |
| Mercredi 17h00 | Fiche entreprise (`#fiche-entreprise`, webhook séparé `DISCORD_WEBHOOK_FICHE`) |
| Tous les jours 12h00 | Question du jour (`#question-du-jour`, webhook séparé `DISCORD_WEBHOOK_QUESTION`) |

Les chiffres viennent de Yahoo Finance (via `yfinance`). Le texte est rédigé par Claude à partir de recherches web ;
chaque post rappelle que ce n'est pas un conseil financier.

## Mise en place (≈ 15 min)

1. **Webhook Discord** : crée le salon `#news-marchés` > Modifier le salon > Intégrations > Webhooks > Nouveau webhook > *Copier l'URL du webhook*.
2. **Clé API Claude** : console.anthropic.com > API keys > Create key. Ajoute un peu de crédit (quelques euros suffisent).
3. **Dépôt GitHub** : crée un dépôt **privé**, dépose-y ce dossier (`bot.py`, `requirements.txt`, `.github/workflows/news.yml`).
4. **Secrets** : dépôt > Settings > Secrets and variables > Actions > New repository secret :
   - `DISCORD_WEBHOOK_URL` = l'URL du webhook
   - `ANTHROPIC_API_KEY` = ta clé
5. **Test** : onglet Actions > « NEVO news » > Run workflow > choisis un type de post, laisse « dry_run » coché : le texte s'affiche dans les logs sans rien publier. Puis relance en décochant dry_run pour publier un vrai post.

Ensuite tout tourne seul.

## Réglages

- Marchés suivis : dictionnaire `MARKETS` en haut de `bot.py`.
- Ton, nombre de puces, consignes : `SYSTEM` et `MODE_PROMPTS` dans `bot.py`.
- Modèle : variable d'environnement `NEVO_MODEL` (défaut `claude-sonnet-5-5`).
- Horaires : créneaux `WINDOWS` dans `bot.py` (heure de Paris, gère l'heure d'été/d'hiver tout seul). Le workflow se lance toutes les 20 min et publie dès qu'un créneau est ouvert, une seule fois par jour (`state.json`). Si GitHub retarde, le post part simplement plus tard dans la plage prévue.

## Coût et limites

- Environ 5 à 10 € par mois en API Claude (recherche web comprise), selon le modèle.
- GitHub peut retarder ou sauter des lancements planifiés : c'est pour ça que le workflow se relance toutes les 20 min. Chaque post enregistre aussi un petit commit (`state.json`), ce qui garde le dépôt actif (GitHub désactive les tâches planifiées d'un dépôt public inactif depuis 60 jours).
- Si Yahoo Finance bloque temporairement (ça arrive depuis les serveurs GitHub), le post du jour échoue : GitHub t'envoie un e-mail d'erreur et tu peux relancer à la main (Run workflow).
- Test hors ligne : `python bot.py --mode recap --mock --dry-run`.

## Déclenchement fiable (cron externe)

Les lancements planifiés de GitHub peuvent être retardés ou sautés (c'est documenté). Pour des posts à l'heure exacte,
un service de cron gratuit (cron-job.org) appelle l'API GitHub. 4 tâches, fuseau Europe/Paris :

| Quand | Corps de la requête (`mode`) |
|---|---|
| Lun-ven 08:00 | `recap` |
| Lun-ven 08:30 | `agenda` |
| Samedi 09:00 | `weekly_review` |
| Dimanche 19:00 | `week_ahead` |

Chaque tâche : `POST https://api.github.com/repos/Freezeuuur/Nevo-Discord/actions/workflows/news.yml/dispatches`
- En-têtes : `Authorization: Bearer <TOKEN>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `User-Agent: nevo-cron`, `Content-Type: application/json`
- Corps : `{"ref":"main","inputs":{"mode":"recap","dry_run":"false"}}`
- `<TOKEN>` : jeton GitHub « fine-grained », limité à ce seul dépôt, permission **Actions : Read and write**.

### Question du jour
5e tâche cron-job.org : tous les jours à 12:00, corps `{"ref":"main","inputs":{"mode":"question","dry_run":"false"}}`.
Thème par jour : lun trading, mar crypto, mer analyse d'entreprise, jeu investissement long terme, ven psychologie/risque,
sam macro, dim culture/débutants. Les 40 dernières questions sont gardées dans `state.json` pour ne pas se répéter.

### Mot du jour
6e tâche cron-job.org : tous les jours à 18:00, corps `{"ref":"main","inputs":{"mode":"mot","dry_run":"false"}}`.
Un terme de vocabulaire expliqué (définition, exemple chiffré, à retenir), même thème par jour que la question.
Les 40 derniers termes sont gardés dans `state.json` (`mot_history`).

### Prix en direct
7e tâche cron-job.org : **toutes les heures** (minute 0, tous les jours), corps `{"ref":"main","inputs":{"mode":"prix","dry_run":"false"}}`.
Un seul message, modifié à chaque lancement : Nasdaq, S&P 500, or, Bitcoin avec prix, variation sur 1 h et sur la journée.
Indices fermés (week-end, nuit) : « marché fermé » + variation de la dernière séance. L'id du message est dans `state.json` (`prix_message_id`) ;
si le message est supprimé, il est recréé au prochain lancement. En cas d'échec de Yahoo, le message reste tel quel (l'heure affichée en bas le montre).

## Fiche entreprise (mode `fiche`)

Chaque mercredi, une grande valeur est choisie dans `FICHE_POOL` (bot.py), sans répéter les 40 dernières.
Les chiffres (cours, capitalisation, perf, PER, marges, dette, dividende) viennent de Yahoo Finance et
sont calculés par le code ; le texte (activité, forces, vigilance, à suivre) est rédigé par Claude avec
3 recherches web max. Tâche cron-job.org : mercredi 17:00, corps
`{"ref":"main","inputs":{"mode":"fiche","dry_run":"false"}}`.
