"""
Vues de l'API.

Toutes les ressources sont cloisonnées par arbre, et un arbre appartient à
l'utilisateur Keycloak qui l'a créé : `owner_email` est renseigné par le serveur
depuis le JWT, jamais par le client.
"""
import hashlib
import logging

import requests
from django.core.exceptions import SuspiciousFileOperation
from django.db import transaction
from django.db.models import Model, Q
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.text import get_valid_filename
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import limits, storage_client
from .defaults import build_defaults
from .gedcom import GedcomExporter, GedcomImporter, category_for, parse_date
from .graph import build_graph, build_timeline
from .models import (
    CardTemplate,
    Citation,
    CustomFieldDef,
    EdgeStyle,
    EnrichmentMatch,
    Event,
    EventTag,
    Family,
    FamilyChild,
    FamilyLayout,
    FamilySpouse,
    ImportJob,
    Individual,
    MediaLink,
    MediaObject,
    NodeLayout,
    NodeStyle,
    Pedigree,
    PersonalName,
    Place,
    ProviderCredential,
    Repository,
    Sex,
    SharedNote,
    Source,
    SpouseRole,
    StyleRule,
    Tree,
    TreeShare,
    TreeViewSettings,
    UserRecord,
)
from .providers import (
    Geocoder,
    ProviderError,
    SearchQuery,
    credential_fields,
    describe_all,
    get_provider,
)
from .serializers import (
    CardTemplateSerializer,
    CitationSerializer,
    CustomFieldDefSerializer,
    EdgeStyleSerializer,
    EnrichmentMatchSerializer,
    EventSerializer,
    FamilyChildSerializer,
    FamilyLayoutSerializer,
    FamilySerializer,
    FamilySpouseSerializer,
    ImportJobSerializer,
    IndividualSerializer,
    IndividualWriteSerializer,
    LayoutBulkSerializer,
    MediaLinkSerializer,
    MediaObjectSerializer,
    NodeLayoutSerializer,
    NodeStyleSerializer,
    PersonalNameSerializer,
    PlaceSerializer,
    RepositorySerializer,
    SharedNoteSerializer,
    SourceSerializer,
    StyleRuleSerializer,
    TreeSerializer,
    TreeShareSerializer,
    TreeViewSettingsSerializer,
)

logger = logging.getLogger(__name__)


class StorageUnavailable(APIException):
    """Levée quand la synchronisation storage (Share/ShareMember) échoue sur un
    chemin où elle ne peut pas être traitée en best-effort : un partage/retrait
    (TreeShareViewSet) qui ne se répercuterait pas dans storage laisserait
    l'accès direct frontend → storage désynchronisé de TreeShare — c'est
    justement ce que cette synchronisation est censée empêcher (cf.
    api/storage_client.py, sync_tree_share)."""

    status_code = 502
    default_detail = 'Stockage indisponible.'
    default_code = 'storage_unavailable'


def id_param(request, name: str) -> str | None:
    """Identifiant passé en paramètre d'URL (`?tree=`, `?individual=`…) : 400 s'il
    n'est pas un entier — passé tel quel à l'ORM, il levait une erreur 500."""
    value = request.query_params.get(name)
    if value and not (value.isascii() and value.isdigit()):
        raise ValidationError({name: ['Identifiant entier attendu.']})
    return value or None


class MeView(APIView):
    """GET /api/me/ — identité de l'utilisateur, créée à la première visite."""

    def get(self, request):
        record, created = UserRecord.objects.get_or_create(
            email=request.user.email,
            defaults={'display_name': request.user.username},
        )
        return Response({
            'email': record.email,
            'username': request.user.username,
            'groups': request.user.claims.get('groups', []),
            'display_name': record.display_name,
            'registered_at': record.registered_at,
            'is_new': created,
            'tree_count': Tree.objects.filter(owner_email=record.email).count(),
        })


# ─────────────────────────────────────────────────────────────────────────────
# Cloisonnement par propriétaire
# ─────────────────────────────────────────────────────────────────────────────

class TreeOwnerMixin:
    """
    Accès à un arbre — partagé par TreeViewSet et toutes les ressources filles.

    Trois niveaux, et tout le reste de l'API en découle :
      · lecture   — le propriétaire, les arbres publics, et les invités (quel que
                    soit leur rôle) ;
      · écriture  — le propriétaire et les invités « éditeur » ;
      · propriété — le propriétaire seul : renommer, publier, supprimer l'arbre et
                    gérer les partages.

    Les ressources filles (individus, familles, événements, médias, styles…)
    n'ont rien à savoir de tout ça : elles remontent à leur arbre par `tree_path`
    et héritent de la règle.
    """

    def visible_trees(self):
        email = self.request.user.email
        return Tree.objects.filter(
            Q(owner_email=email) | Q(is_public=True) | Q(shares__email=email),
        ).distinct()

    def editable_trees(self):
        email = self.request.user.email
        return Tree.objects.filter(
            Q(owner_email=email)
            | Q(shares__email=email, shares__role=TreeShare.Role.EDITOR),
        ).distinct()

    def owned_trees(self):
        return Tree.objects.filter(owner_email=self.request.user.email)

    def check_tree(self, tree: Tree) -> None:
        """Droit d'écrire dans l'arbre : le propriétaire, ou un invité « éditeur »."""
        if not self.editable_trees().filter(pk=tree.pk).exists():
            raise PermissionDenied("Vous n’avez pas le droit de modifier cet arbre.")

    def check_owner(self, tree: Tree) -> None:
        """Droit sur l'arbre lui-même : le partager, le renommer, le supprimer."""
        if tree.owner_email != self.request.user.email:
            raise PermissionDenied("Seul le propriétaire de l’arbre peut faire cela.")

    def role_on(self, tree: Tree) -> str:
        if tree.owner_email == self.request.user.email:
            return 'OWNER'
        share = tree.shares.filter(email=self.request.user.email).first()
        return share.role if share else 'VIEWER'


def check_same_tree(tree: Tree | None, validated: dict) -> None:
    """
    Toute référence reçue en entrée doit appartenir au même arbre que la
    ressource écrite.

    Le contrôle d'écriture (`check_tree`) ne porte que sur l'arbre de la
    ressource ; or un même corps de requête désigne souvent d'autres objets
    (la personne d'un événement, le conjoint d'une famille, le style d'une
    règle…), que les sérialiseurs acceptent par simple clé primaire. Sans cette
    vérification, on rattachait à SON arbre un objet d'un arbre privé d'autrui
    — de quoi le lire (relations, graphe) ou l'altérer (un « décès »).

    Générique à dessein : toute valeur validée qui est un arbre, ou un objet
    portant `tree`, est contrôlée — un champ ajouté demain l'est d'office.
    """
    if tree is None:
        return
    for field, value in validated.items():
        if isinstance(value, Tree):
            other = value.pk
        elif isinstance(value, Model) and hasattr(value, 'tree_id'):
            other = value.tree_id
        else:
            continue
        if other != tree.pk:
            # Mot pour mot la réponse de DRF à un identifiant inexistant : le
            # refus ne doit pas dire si l'objet existe dans un arbre que
            # l'appelant ne peut pas lire.
            raise ValidationError({field: [f'Invalid pk "{value.pk}" - object does not exist.']})


class OwnedTreeMixin(TreeOwnerMixin):
    """
    Restreint le queryset aux objets des arbres visibles par l'utilisateur.

    `tree_path` est le chemin ORM qui mène de l'objet à son arbre — c'est ce qui
    permet d'appliquer la même règle de propriété à toutes les ressources filles.
    """

    tree_path = 'tree'

    def get_queryset(self):
        qs = super().get_queryset()
        trees = (
            self.visible_trees()
            if self.request.method in ('GET', 'HEAD')
            else self.editable_trees()
        )
        qs = qs.filter(**{f'{self.tree_path}__in': trees})

        # ?tree=<id> — filtre systématique côté client, l'arbre courant.
        tree_id = id_param(self.request, 'tree')
        if tree_id:
            qs = qs.filter(**{self.tree_path: tree_id})
        return qs

    def _tree_of(self, validated: dict) -> Tree | None:
        """
        Remonte de l'objet écrit jusqu'à son arbre, en suivant `tree_path`.

        Le filtrage par queryset ne protège que les objets existants : sans cette
        vérification, une création pourrait viser l'arbre d'un autre utilisateur,
        puisque `tree` (ou le parent) est fourni par le client.
        """
        parts = self.tree_path.split('__')
        obj = validated.get(parts[0])
        for part in parts[1:]:
            obj = getattr(obj, part, None)
        return obj if isinstance(obj, Tree) else None

    def check_target(self, data) -> None:
        """
        Refuse AVANT toute validation une écriture visant un arbre où l'appelant
        n'écrit pas — ou un arbre, un parent, qui n'existe pas : même réponse.

        La validation du corps parle de ce que l'arbre contient déjà (« ce nom
        de lieu est pris », « cet identifiant n'existe pas ») : passée avant le
        contrôle d'accès, elle renseignait n'importe qui sur un arbre privé.
        """
        parts = self.tree_path.split('__')
        raw = data.get(parts[0]) if hasattr(data, 'get') else None
        if raw in (None, ''):
            return
        related = self.queryset.model._meta.get_field(parts[0]).related_model
        try:
            obj = related.objects.filter(pk=raw).first()
        except (TypeError, ValueError):
            return  # pas un identifiant : la validation le dira (400)
        for part in parts[1:]:
            obj = getattr(obj, part, None)
        if obj is None or not self.editable_trees().filter(pk=obj.pk).exists():
            raise PermissionDenied("Vous n’avez pas le droit de modifier cet arbre.")

    def create(self, request, *args, **kwargs):
        self.check_target(request.data)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        self.get_object()  # 404 d'abord si l'objet lui-même est hors de portée
        self.check_target(request.data)
        return super().update(request, *args, **kwargs)

    def check_write(self, serializer) -> None:
        """Droit d'écrire dans l'arbre visé, et cohérence des références reçues.

        Point de passage unique de toute création ou modification d'une
        ressource fille : un `perform_create`/`perform_update` redéfini doit
        l'appeler (ou appeler `super()`)."""
        tree = self._tree_of(serializer.validated_data)
        if tree is not None:
            # Interdit aussi de *déplacer* un objet vers l'arbre d'autrui.
            self.check_tree(tree)
        elif serializer.instance is not None:
            # Modification qui ne redit pas son arbre : celui de l'objet existant.
            tree = serializer.instance
            for part in self.tree_path.split('__'):
                tree = getattr(tree, part, None)
        check_same_tree(tree, serializer.validated_data)

    def perform_create(self, serializer):
        self.check_write(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self.check_write(serializer)
        serializer.save()


class TreeViewSet(TreeOwnerMixin, viewsets.ModelViewSet):
    """CRUD des arbres, plus le graphe, la frise, l'import et l'export GEDCOM."""

    serializer_class = TreeSerializer
    queryset = Tree.objects.all()

    def get_queryset(self):
        # L'arbre lui-même (le renommer, le publier, le supprimer) reste au seul
        # propriétaire. Le contenu, lui, est ouvert aux éditeurs invités — d'où
        # `editable_trees` pour les actions qui écrivent *dans* l'arbre (réglages
        # de vue, import GEDCOM…) et non *sur* lui.
        if self.action in ('update', 'partial_update', 'destroy'):
            return self.owned_trees()
        if self.request.method in ('GET', 'HEAD'):
            return self.visible_trees()
        return self.editable_trees()

    def get_serializer_context(self):
        # Le sérialiseur annonce à chacun son rôle sur l'arbre : l'interface s'en
        # sert pour masquer ce que l'utilisateur n'a pas le droit de faire.
        return {**super().get_serializer_context(), 'role_of': self.role_on}

    def perform_create(self, serializer):
        tree = serializer.save(
            owner_email=self.request.user.email,
            submitter_name=self.request.user.username,
        )
        # Un arbre neuf doit être affichable immédiatement : styles, gabarits, réglages.
        build_defaults(tree)
        # Provisionne tout de suite le partage storage de l'arbre (propriétaire
        # en membre écriture) : best-effort, contrairement à TreeShareViewSet.
        # Un arbre neuf n'a encore ni média ni partage — un échec ici n'ouvre ni
        # ne ferme aucun accès, et le prochain appel à sync_tree_share (premier
        # partage créé, ou premier média) rattrapera l'état.
        try:
            storage_client.sync_tree_share(tree)
        except storage_client.StorageClientError as exc:
            logger.warning('Synchronisation storage échouée pour l’arbre %s : %s', tree.pk, exc)

    @extend_schema(
        summary='Graphe complet de l’arbre',
        description='Nœuds (cartes prêtes à afficher, styles résolus), jonctions '
                    'familiales, liens et gabarits. C’est la seule requête dont a '
                    'besoin la page principale.',
    )
    @action(detail=True, methods=['get'])
    def graph(self, request, pk=None):
        return Response(build_graph(self.get_object()))

    @extend_schema(summary='Export GEDCOM 7.0')
    @action(detail=True, methods=['get'])
    def gedcom(self, request, pk=None):
        tree = self.get_object()
        content = GedcomExporter(tree).run()
        response = HttpResponse(content, content_type='text/vnd.familysearch.gedcom; charset=utf-8')
        # Le nom est un texte libre : guillemets et retours à la ligne cassaient
        # l'en-tête (un retour à la ligne y valait une erreur 500).
        try:
            nom = get_valid_filename(tree.name)
        except SuspiciousFileOperation:
            nom = 'arbre'
        response['Content-Disposition'] = f'attachment; filename="{nom}.ged"'
        return response

    @extend_schema(
        summary='Import GEDCOM',
        description='Envoyer le fichier en multipart (champ « file ») ou son contenu '
                    'texte dans le corps JSON (champ « content »).',
    )
    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, JSONParser])
    def import_gedcom(self, request, pk=None):
        tree = self.get_object()
        self.check_tree(tree)
        # Avant toute lecture du corps : le fichier est ensuite lu en entier en
        # mémoire, et sans ce plafond un envoi multipart n'avait aucune limite.
        limits.check_request_body(request)

        upload = request.FILES.get('file')
        if upload:
            filename = upload.name
            content = upload.read().decode('utf-8', errors='replace')
        else:
            filename = request.data.get('filename', 'import.ged')
            content = request.data.get('content', '')

        if not content.strip():
            raise ValidationError('Aucun contenu GEDCOM reçu.')

        job = ImportJob.objects.create(tree=tree, filename=filename, source='gedcom')
        try:
            with transaction.atomic():
                counts = GedcomImporter(tree).run(content)
        except Exception as exc:
            job.status = ImportJob.Status.FAILED
            job.log = str(exc)
            job.save(update_fields=['status', 'log'])
            raise ValidationError(f'Import impossible : {exc}') from exc

        job.status = ImportJob.Status.DONE
        job.counts = counts
        job.save(update_fields=['status', 'counts'])
        return Response(ImportJobSerializer(job).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Enregistrer les positions déplacées à la souris',
        request=LayoutBulkSerializer,
    )
    @action(detail=True, methods=['post'])
    def layout(self, request, pk=None):
        tree = self.get_object()
        self.check_tree(tree)

        serializer = LayoutBulkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        individual_ids = {i.pk for i in tree.individuals.all()}
        family_ids = {f.pk for f in tree.families.all()}
        saved = 0

        for position in serializer.validated_data['positions']:
            fields = {'x': position['x'], 'y': position['y'], 'pinned': position['pinned']}
            if indi_id := position.get('individual'):
                if indi_id not in individual_ids:
                    continue
                NodeLayout.objects.update_or_create(individual_id=indi_id, defaults=fields)
            else:
                fam_id = position['family']
                if fam_id not in family_ids:
                    continue
                FamilyLayout.objects.update_or_create(family_id=fam_id, defaults=fields)
            saved += 1

        return Response({'saved': saved})

    @extend_schema(
        summary='Géocoder tous les lieux de l’arbre',
        description='Utilise la clé « geoapify_key » du coffre de l’utilisateur '
                    '(fournisseur « nominatim ») ; sans elle, Nominatim (OpenStreetMap).',
    )
    @action(detail=True, methods=['post'])
    def geocode(self, request, pk=None):
        tree = self.get_object()
        self.check_tree(tree)

        geocoder = Geocoder(_credentials(request, GEOCODER_KEY))
        done, failed = 0, 0

        for place in tree.places.filter(latitude__isnull=True):
            try:
                hit = geocoder.geocode(place.name)
            except ProviderError as exc:
                return Response({'detail': exc.message, 'geocoded': done}, status=exc.status)
            if not hit:
                failed += 1
                continue
            place.latitude = hit['latitude']
            place.longitude = hit['longitude']
            place.geocode_provider = hit['provider']
            place.geocoded_at = timezone.now()
            place.save(update_fields=['latitude', 'longitude', 'geocode_provider', 'geocoded_at'])
            done += 1

        return Response({'geocoded': done, 'not_found': failed})

    @extend_schema(summary='Réglages de vue de l’arbre')
    @action(detail=True, methods=['get', 'patch'], url_path='settings')
    def view_settings(self, request, pk=None):
        tree = self.get_object()
        settings_obj, _ = TreeViewSettings.objects.get_or_create(tree=tree)

        if request.method == 'PATCH':
            self.check_tree(tree)
            serializer = TreeViewSettingsSerializer(settings_obj, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            # Individu racine, gabarits et styles par défaut : ceux de CET arbre.
            check_same_tree(tree, serializer.validated_data)
            serializer.save()
            return Response(serializer.data)

        return Response(TreeViewSettingsSerializer(settings_obj).data)


# ─────────────────────────────────────────────────────────────────────────────
# Données généalogiques
# ─────────────────────────────────────────────────────────────────────────────

class IndividualViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Individual.objects.select_related('tree').prefetch_related(
        'names', 'events__place', 'media_links__media__tree',
    )
    serializer_class = IndividualSerializer

    def get_serializer_class(self):
        if self.action in ('create', 'update', 'partial_update'):
            return IndividualWriteSerializer
        return IndividualSerializer

    @extend_schema(
        summary='Supprimer une personne',
        description='Sa fiche, ses noms, ses événements, ses médias et ses liens de '
                    'parenté disparaissent avec elle (cascade). Les personnes qui lui '
                    'étaient reliées restent dans l’arbre ; seules les familles qu’elle '
                    'laisse vides sont supprimées.',
    )
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        # Les familles auxquelles la personne appartenait doivent être relevées
        # AVANT sa suppression : ses lignes de lien partent en cascade avec elle,
        # et l'information serait alors perdue.
        families = list(
            Family.objects.filter(
                Q(spouses__individual=instance) | Q(children__individual=instance),
            ).distinct(),
        )

        with transaction.atomic():
            super().perform_destroy(instance)
            for family in families:
                prune_family(family)

    @extend_schema(
        summary='Frise chronologique de la vie d’un individu',
        description='Événements personnels, familiaux et naissances des enfants, '
                    'triés, avec le détail complet de chacun (cliquable dans la grande carte).',
    )
    @action(detail=True, methods=['get'])
    def timeline(self, request, pk=None):
        return Response(build_timeline(self.get_object()))

    @extend_schema(
        summary='Relations d’une personne (parents, fratrie, unions, enfants)',
        description='Structuré par famille, comme en GEDCOM : il n’existe pas de lien '
                    'direct « X est le père de Y », tout passe par la famille. Chaque '
                    'entrée porte l’identifiant de son lien (link), pour pouvoir le '
                    'modifier ou le supprimer.',
    )
    @action(detail=True, methods=['get'])
    def relations(self, request, pk=None):
        return Response(describe_relations(self.get_object()))

    @extend_schema(
        summary='Ajouter un proche',
        description='Crée le lien — et la famille qui le porte si elle n’existe pas encore. '
                    'Corps : {"relation": "PARENT|SPOUSE|CHILD|SIBLING", '
                    '"individual": <id existant>} ou, pour créer la personne au passage, '
                    '{"relation": "...", "givn": "Jean", "surn": "Dupont", "sex": "M"}. '
                    'Renvoie les relations mises à jour.',
    )
    @action(detail=True, methods=['post'])
    def add_relative(self, request, pk=None):
        individual = self.get_object()
        self.check_tree(individual.tree)

        relation = (request.data.get('relation') or '').upper()
        if relation not in ('PARENT', 'SPOUSE', 'CHILD', 'SIBLING'):
            raise ValidationError('« relation » doit valoir PARENT, SPOUSE, CHILD ou SIBLING.')

        with transaction.atomic():
            other = self._resolve_relative(request, individual.tree)
            if other.pk == individual.pk:
                raise ValidationError('Une personne ne peut pas être son propre proche.')
            link_relative(individual, other, relation, pedigree=request.data.get('pedigree'))

        return Response(describe_relations(individual), status=status.HTTP_201_CREATED)

    def _resolve_relative(self, request, tree: Tree) -> Individual:
        """Le proche est soit déjà dans l'arbre, soit créé à la volée depuis son nom."""
        if individual_id := request.data.get('individual'):
            other = Individual.objects.filter(pk=individual_id, tree=tree).first()
            if other is None:
                raise ValidationError('Cette personne n’appartient pas à l’arbre.')
            return other

        givn = (request.data.get('givn') or '').strip()
        surn = (request.data.get('surn') or '').strip()
        if not (givn or surn):
            raise ValidationError('Fournir « individual », ou un nom pour créer la personne.')

        sex = request.data.get('sex', Sex.UNKNOWN)
        other = Individual.objects.create(
            tree=tree, sex=sex if sex in Sex.values else Sex.UNKNOWN,
        )
        PersonalName.objects.create(individual=other, givn=givn, surn=surn, is_primary=True)
        return other


class PersonalNameViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = PersonalName.objects.select_related('individual')
    serializer_class = PersonalNameSerializer
    tree_path = 'individual__tree'


class FamilyViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Family.objects.prefetch_related('spouses', 'children', 'events')
    serializer_class = FamilySerializer

    @extend_schema(summary='Ajouter un conjoint à la famille')
    @action(detail=True, methods=['post'])
    def add_spouse(self, request, pk=None):
        family = self.get_object()
        individual = self._individual(request, family)
        role = request.data.get('role')
        if role not in SpouseRole.values:
            # Le rôle GEDCOM se déduit du sexe quand il n'est pas imposé.
            role = {
                Sex.MALE: SpouseRole.HUSBAND, Sex.FEMALE: SpouseRole.WIFE,
            }.get(individual.sex, SpouseRole.PARTNER)

        link, _ = FamilySpouse.objects.get_or_create(
            family=family, individual=individual, defaults={'role': role},
        )
        return Response(FamilySpouseSerializer(link).data, status=status.HTTP_201_CREATED)

    @extend_schema(summary='Ajouter un enfant à la famille')
    @action(detail=True, methods=['post'])
    def add_child(self, request, pk=None):
        family = self.get_object()
        individual = self._individual(request, family)
        # Même défaut sûr que « ajouter un proche » : une valeur hors GEDCOM
        # (PEDI) n'entre pas en base, où rien d'autre ne la vérifie.
        pedigree = request.data.get('pedigree')
        link, _ = FamilyChild.objects.get_or_create(
            family=family,
            individual=individual,
            defaults={
                'pedigree': pedigree if pedigree in Pedigree.values else Pedigree.BIRTH,
                'order': family.children.count(),
            },
        )
        return Response(FamilyChildSerializer(link).data, status=status.HTTP_201_CREATED)

    def _individual(self, request, family) -> Individual:
        individual_id = request.data.get('individual')
        if not individual_id:
            raise ValidationError('Champ « individual » requis.')
        try:
            # Le même arbre : sans ce filtre, on pourrait rattacher l'individu d'autrui.
            return Individual.objects.get(pk=individual_id, tree=family.tree)
        except Individual.DoesNotExist as exc:
            raise ValidationError('Cet individu n’appartient pas à l’arbre.') from exc


class TreeShareViewSet(TreeOwnerMixin, viewsets.ModelViewSet):
    """
    Partages d'un arbre — visibles et modifiables par son seul propriétaire.

    Inviter quelqu'un déjà invité ne provoque pas d'erreur : cela change son rôle.
    C'est le geste attendu (« finalement, je lui donne l'édition »), et une
    contrainte d'unicité renverrait sinon un 400 incompréhensible.
    """

    queryset = TreeShare.objects.select_related('tree')
    serializer_class = TreeShareSerializer

    def get_queryset(self):
        qs = super().get_queryset().filter(tree__in=self.owned_trees())
        if tree_id := id_param(self.request, 'tree'):
            qs = qs.filter(tree=tree_id)
        return qs

    def create(self, request, *args, **kwargs):
        # Avant la validation, et sans distinguer « arbre d'autrui » d'« arbre
        # inexistant » : la réponse ne dit pas si l'identifiant existe.
        raw = request.data.get('tree')
        if raw not in (None, ''):
            try:
                owned = self.owned_trees().filter(pk=raw).exists()
            except (TypeError, ValueError):
                owned = True  # pas un identifiant : la validation le dira (400)
            if not owned:
                raise PermissionDenied("Seul le propriétaire de l’arbre peut faire cela.")

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        tree = serializer.validated_data['tree']
        self.check_owner(tree)

        email = serializer.validated_data['email']
        if email == tree.owner_email:
            raise ValidationError('Cet arbre vous appartient déjà.')

        try:
            with transaction.atomic():
                share, _ = TreeShare.objects.update_or_create(
                    tree=tree,
                    email=email,
                    defaults={
                        'role': serializer.validated_data.get('role', TreeShare.Role.VIEWER),
                        'invited_by': request.user.email,
                    },
                )
                # Réplique TreeShare en Share/ShareMember réels côté storage :
                # c'est ce qui rend sûr l'accès direct frontend → storage
                # (storage_client.media_url). Dans la même transaction locale
                # que l'upsert : un échec ici fait échouer la requête (502) et
                # annule aussi le TreeShare, plutôt que de laisser un partage
                # « actif » côté app mais invisible pour storage.
                storage_client.sync_tree_share(tree)
        except storage_client.StorageClientError as exc:
            # Message fixe : l'erreur d'origine porte l'adresse interne de storage.
            logger.warning('Synchronisation storage échouée pour l’arbre %s : %s', tree.pk, exc)
            raise StorageUnavailable() from exc
        return Response(self.get_serializer(share).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        self.check_owner(serializer.instance.tree)
        # Un partage ne change jamais d'arbre : sans cela, le propriétaire d'un
        # arbre quelconque déplaçait son partage sur l'arbre d'autrui et s'y
        # donnait l'édition (seul l'arbre d'ORIGINE est contrôlé ci-dessus).
        cible = serializer.validated_data.get('tree')
        if cible is not None and cible.pk != serializer.instance.tree_id:
            raise ValidationError('Un partage ne peut pas être déplacé vers un autre arbre.')
        if serializer.validated_data.get('email') == serializer.instance.tree.owner_email:
            raise ValidationError('Cet arbre vous appartient déjà.')
        try:
            with transaction.atomic():
                serializer.save()
                storage_client.sync_tree_share(serializer.instance.tree)
        except storage_client.StorageClientError as exc:
            # Message fixe : l'erreur d'origine porte l'adresse interne de storage.
            logger.warning('Synchronisation storage échouée pour l’arbre %s : %s',
                           serializer.instance.tree_id, exc)
            raise StorageUnavailable() from exc

    def perform_destroy(self, instance):
        self.check_owner(instance.tree)
        tree = instance.tree
        try:
            with transaction.atomic():
                super().perform_destroy(instance)
                storage_client.sync_tree_share(tree)
        except storage_client.StorageClientError as exc:
            # Message fixe : l'erreur d'origine porte l'adresse interne de storage.
            logger.warning('Synchronisation storage échouée pour l’arbre %s : %s', tree.pk, exc)
            raise StorageUnavailable() from exc


def prune_family(family: Family | None) -> None:
    """
    Supprime la famille qui ne relie plus personne, après le retrait d'un membre.

    En dessous de deux membres, une famille ne porte plus aucun lien : un conjoint
    resté seul, ou un enfant sans parent, ne relie rien. Deux enfants sans parents,
    eux, forment bien une fratrie (c'est ce que crée « ajouter un frère ») : le
    seuil porte donc sur le nombre total de membres, pas sur la présence de
    conjoints.

    Sans cette purge, retirer le dernier lien laisse dans l'arbre un nœud de
    jonction flottant, relié à personne — et la famille continue de porter la date
    de mariage d'une union qui n'existe plus.
    """
    if family is None:
        return
    if family.spouses.count() + family.children.count() < 2:
        family.delete()


class FamilySpouseViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = FamilySpouse.objects.all()
    serializer_class = FamilySpouseSerializer
    tree_path = 'family__tree'

    def perform_destroy(self, instance):
        family = instance.family
        with transaction.atomic():
            super().perform_destroy(instance)
            prune_family(family)


class FamilyChildViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = FamilyChild.objects.all()
    serializer_class = FamilyChildSerializer
    tree_path = 'family__tree'

    def perform_destroy(self, instance):
        family = instance.family
        with transaction.atomic():
            super().perform_destroy(instance)
            prune_family(family)


#: Un de ces événements chez une personne signifie qu'elle est décédée.
DEATH_TAGS = [EventTag.DEAT, EventTag.BURI, EventTag.CREM]


def refresh_is_living(individual: Individual | None) -> None:
    """
    Aligne `is_living` sur les faits : ajouter un décès grise la carte, le retirer
    la ramène parmi les vivants. Sans cela, la date de décès resterait masquée sur
    les cartes (les gabarits la cachent tant que la personne est « vivante »).
    """
    if individual is None:
        return
    is_living = not individual.events.filter(tag__in=DEATH_TAGS).exists()
    if is_living != individual.is_living:
        individual.is_living = is_living
        individual.save(update_fields=['is_living'])


class EventViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Event.objects.select_related('place')
    serializer_class = EventSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        # L'éditeur d'une fiche ne veut que les événements de cette personne
        # (ou de ses familles, pour le mariage et le divorce).
        if individual := id_param(self.request, 'individual'):
            qs = qs.filter(individual=individual)
        if family := id_param(self.request, 'family'):
            qs = qs.filter(family=family)
        return qs

    def perform_create(self, serializer):
        super().perform_create(serializer)
        refresh_is_living(serializer.instance.individual)

    def perform_update(self, serializer):
        previous = serializer.instance.individual
        super().perform_update(serializer)
        # Le tag a pu changer (un décès requalifié en inhumation, ou l'inverse),
        # et l'événement a pu être rattaché à quelqu'un d'autre.
        refresh_is_living(previous)
        refresh_is_living(serializer.instance.individual)

    def perform_destroy(self, instance):
        individual = instance.individual
        super().perform_destroy(instance)
        refresh_is_living(individual)

    @extend_schema(
        summary='Catalogue des types d’événements',
        description='Alimente les listes déroulantes : libellé, catégorie de frise, '
                    'portée (individu ou famille) et nature (événement ou attribut).',
    )
    @action(detail=False, methods=['get'])
    def types(self, request):
        from .models import ATTRIBUTE_TAGS, FAMILY_TAGS

        return Response([
            {
                'tag': tag.value,
                'label': tag.label,
                'category': category_for(tag.value),
                'scope': 'FAMILY' if tag in FAMILY_TAGS else 'INDIVIDUAL',
                'is_attribute': tag in ATTRIBUTE_TAGS,
            }
            for tag in EventTag
        ])


class PlaceViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Place.objects.all()
    serializer_class = PlaceSerializer

    @extend_schema(summary='Géocoder ce lieu')
    @action(detail=True, methods=['post'])
    def geocode(self, request, pk=None):
        place = self.get_object()
        self.check_tree(place.tree)

        try:
            hit = Geocoder(_credentials(request, GEOCODER_KEY)).geocode(place.name)
        except ProviderError as exc:
            return Response({'detail': exc.message}, status=exc.status)

        if not hit:
            return Response({'detail': 'Lieu introuvable.'}, status=status.HTTP_404_NOT_FOUND)

        place.latitude = hit['latitude']
        place.longitude = hit['longitude']
        place.geocode_provider = hit['provider']
        place.geocoded_at = timezone.now()
        place.save(update_fields=['latitude', 'longitude', 'geocode_provider', 'geocoded_at'])
        return Response(PlaceSerializer(place).data)


class MediaObjectViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = MediaObject.objects.select_related('tree')
    serializer_class = MediaObjectSerializer
    parser_classes = [JSONParser, MultiPartParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Avant toute lecture du corps (l'analyse est paresseuse) : un corps plus
        # gros que le plus gros envoi légitime n'est ni lu ni écrit sur le disque.
        if request.method in ('POST', 'PUT', 'PATCH'):
            limits.check_request_body(request)

    def create(self, request, *args, **kwargs):
        """Accepte aussi bien un upload multipart (« file ») que du base64 (« data_base64 »)."""
        upload = request.FILES.get('file')
        if upload is None:
            return super().create(request, *args, **kwargs)

        # Taille exacte du fichier, avant de le lire et avant tout appel à storage.
        limits.check_media_size(upload.size)
        tree = self._tree_from(request.data.get('tree'))
        blob = upload.read()
        mime = upload.content_type or 'application/octet-stream'
        # Les octets partent vers storage AVANT la création de la fiche : une
        # fiche sans contenu apparaîtrait dans la galerie comme une image cassée,
        # alors qu'un blob sans fiche n'est qu'un orphelin que rien ne sert.
        try:
            storage_path = storage_client.upload_bytes(
                blob, upload.name, mime, namespace=storage_client.namespace_for_tree(tree.pk),
            )
        except storage_client.StorageClientError as exc:
            # Message fixe : l'erreur d'origine porte l'adresse interne de storage.
            logger.warning('Appel storage échoué : %s', exc)
            return Response({'detail': StorageUnavailable.default_detail},
                            status=status.HTTP_502_BAD_GATEWAY)
        media = MediaObject.objects.create(
            tree=tree,
            title=request.data.get('title', '') or upload.name,
            filename=upload.name,
            mime=mime,
            storage_path=storage_path,
            size=len(blob),
            checksum=hashlib.sha256(blob).hexdigest(),
        )

        # Rattachement immédiat si un individu est fourni : c'est le geste courant
        # (« ajouter la photo de cette personne »).
        if individual_id := request.data.get('individual'):
            individual = Individual.objects.filter(pk=individual_id, tree=tree).first()
            if individual:
                # Envoyer une photo depuis la carte, c'est en changer le portrait :
                # la nouvelle devient primaire et l'ancienne est déclassée. Auparavant
                # le lien n'était primaire que si la personne n'en avait pas déjà un,
                # si bien que seule la toute première photo s'affichait : les suivantes
                # étaient bien enregistrées, mais restaient invisibles.
                # L'ancienne photo n'est pas supprimée : elle reste dans la galerie.
                with transaction.atomic():
                    link = MediaLink.objects.create(
                        media=media,
                        individual=individual,
                        is_primary=True,
                    )
                    demote_other_photos(link)

        serializer = self.get_serializer(media)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def _tree_from(self, tree_id) -> Tree:
        # Même règle que l'envoi en base64 (check_write) : le propriétaire et les
        # invités « éditeur ». Le frontend n'envoie qu'en multipart — réservé au
        # propriétaire, ce chemin privait les éditeurs de tout ajout de photo.
        try:
            tree = self.editable_trees().filter(pk=tree_id).first()
        except (TypeError, ValueError):
            tree = None
        if tree is None:
            raise ValidationError('Arbre inconnu ou non autorisé.')
        return tree

    @extend_schema(
        summary='Contenu binaire du média',
        description='Sert la photo. Authentification par l’en-tête « Authorization: Bearer » '
                    'seul : le frontend charge l’image par HttpClient (Blob) et l’affiche en '
                    'URL blob:. Un jeton en paramètre d’URL n’est pas lu (il finirait dans '
                    'l’historique, les journaux et le Referer).',
    )
    @action(detail=True, methods=['get'], url_path='file')
    def file(self, request, pk=None):
        """Proxie les octets depuis storage.

        Depuis la synchronisation TreeShare → Share/ShareMember, cette route
        n'est plus le chemin principal : le sérialiseur renvoie une URL storage
        directe (storage_client.media_url) pour tout arbre privé. Elle reste
        nécessaire pour deux cas : un arbre public (Tree.is_public — storage n'a
        aucune façon d'exprimer « tout utilisateur de cette app », voir le
        docstring de storage_client.py) et le repli dev local sans DOMAIN
        configuré. Le cloisonnement reste ici : get_object() applique le
        queryset d'OwnedTreeMixin (arbres visibles), storage ne connaît ni
        Tree.owner_email, ni is_public — seulement, pour un arbre privé, les
        ShareMember répliqués depuis TreeShare."""
        media = self.get_object()
        if not media.storage_path:
            return Response(
                {'detail': 'Ce média est externe.', 'external_url': media.external_url},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            upstream = storage_client.download(
                media.storage_path, namespace=storage_client.namespace_for_tree(media.tree_id),
            )
        except storage_client.StorageClientError as exc:
            # Message fixe : l'erreur d'origine porte l'adresse interne de storage.
            logger.warning('Appel storage échoué : %s', exc)
            return Response({'detail': StorageUnavailable.default_detail},
                            status=status.HTTP_502_BAD_GATEWAY)

        # Le type vient de l'envoyeur (multipart, base64, GEDCOM) : servi tel
        # quel sur l'origine de l'API, un HTML ou un SVG y exécuterait son script.
        # Hors des types d'affichage sûrs : octets bruts, en pièce jointe.
        mime = (media.mime or '').split(';', 1)[0].strip().lower()
        inline = mime in INLINE_MIME_TYPES
        response = StreamingHttpResponse(
            upstream.iter_content(chunk_size=65536),
            content_type=media.mime if inline else 'application/octet-stream',
        )
        response['X-Content-Type-Options'] = 'nosniff'
        if not inline:
            response['Content-Disposition'] = 'attachment'
        if media.size:
            response['Content-Length'] = str(media.size)
        # Immuable : le contenu d'un média ne change jamais, seule sa fiche évolue.
        response['Cache-Control'] = 'private, max-age=86400'
        return response


#: Types de média servis en ligne par le proxy — ni HTML, ni SVG, ni XML.
INLINE_MIME_TYPES = frozenset({
    'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif', 'image/bmp',
    'image/tiff', 'application/pdf',
})


def demote_other_photos(link: MediaLink) -> None:
    """
    Un seul portrait par personne : le lien primaire qui arrive chasse l'ancien.

    C'est l'invariant dont dépendent la carte et la fiche, qui lisent le lien
    primaire — jamais le plus récent. Deux liens primaires et l'affichage devient
    arbitraire.
    """
    if not link.individual_id or not link.is_primary:
        return
    MediaLink.objects.filter(
        individual_id=link.individual_id, is_primary=True,
    ).exclude(pk=link.pk).update(is_primary=False)


def promote_remaining_photo(individual_id: int | None) -> None:
    """
    Rend un portrait à la personne qui vient de perdre le sien.

    Sans cela, supprimer la photo affichée laisserait la carte sans portrait alors
    que la galerie en contient encore : la plus récente des restantes prend le relais.
    """
    if not individual_id:
        return

    links = MediaLink.objects.filter(individual_id=individual_id)
    if links.filter(is_primary=True).exists():
        return

    if latest := links.order_by('-id').first():
        latest.is_primary = True
        latest.save(update_fields=['is_primary'])


class MediaLinkViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = MediaLink.objects.select_related('media__tree')
    serializer_class = MediaLinkSerializer
    tree_path = 'media__tree'

    def perform_create(self, serializer):
        # check_write : sans lui, créer un lien n'était soumis à AUCUN contrôle
        # d'écriture (un invité en lecture changeait un portrait, un étranger
        # liait le média d'un arbre privé).
        self.check_write(serializer)
        link = serializer.save()
        demote_other_photos(link)

    def perform_update(self, serializer):
        self.check_write(serializer)
        # Choisir une photo de la galerie comme portrait doit déclasser l'ancienne.
        with transaction.atomic():
            link = serializer.save()
            demote_other_photos(link)

    def perform_destroy(self, instance):
        individual_id = instance.individual_id
        media = instance.media

        with transaction.atomic():
            super().perform_destroy(instance)
            # Les photos sont stockées en binaire dans la base : un média que plus
            # aucun lien ne réclame n'a pas à continuer d'y occuper de la place.
            if not media.links.exists():
                media.delete()
            promote_remaining_photo(individual_id)


class SourceViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Source.objects.all()
    serializer_class = SourceSerializer


class RepositoryViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Repository.objects.all()
    serializer_class = RepositorySerializer


class CitationViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = Citation.objects.select_related('source')
    serializer_class = CitationSerializer
    tree_path = 'source__tree'


class SharedNoteViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = SharedNote.objects.all()
    serializer_class = SharedNoteSerializer


# ─────────────────────────────────────────────────────────────────────────────
# Styles, gabarits et positions
# ─────────────────────────────────────────────────────────────────────────────

class NodeStyleViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = NodeStyle.objects.all()
    serializer_class = NodeStyleSerializer


class StyleRuleViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = StyleRule.objects.select_related('style')
    serializer_class = StyleRuleSerializer


class EdgeStyleViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = EdgeStyle.objects.all()
    serializer_class = EdgeStyleSerializer


class CardTemplateViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = CardTemplate.objects.all()
    serializer_class = CardTemplateSerializer

    @extend_schema(
        summary='Aperçu du gabarit sur un individu réel',
        description='Renvoie la carte telle qu’elle serait affichée : champs résolus '
                    'et style appliqué. Sert à l’aperçu direct de la page de paramétrage.',
    )
    @action(detail=True, methods=['get'])
    def preview(self, request, pk=None):
        from .graph import individual_card, resolve_style

        template = self.get_object()
        individual_id = id_param(request, 'individual')

        individual = (
            Individual.objects
            .prefetch_related('names', 'events__place', 'media_links__media')
            .filter(tree=template.tree, **({'pk': individual_id} if individual_id else {}))
            .first()
        )
        if individual is None:
            return Response({'detail': 'Aucun individu dans cet arbre pour l’aperçu.'},
                            status=status.HTTP_404_NOT_FOUND)

        card = individual_card(individual, template.tree)
        settings_obj, _ = TreeViewSettings.objects.get_or_create(tree=template.tree)
        rules = list(template.tree.style_rules.select_related('style').filter(enabled=True))
        card['style'] = resolve_style(card, rules, settings_obj.default_node_style, None)

        payload = {'card': card, 'template': CardTemplateSerializer(template).data}
        if template.kind == CardTemplate.Kind.FULL:
            payload['timeline'] = build_timeline(individual)
        return Response(payload)


class NodeLayoutViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = NodeLayout.objects.all()
    serializer_class = NodeLayoutSerializer
    tree_path = 'individual__tree'


class FamilyLayoutViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = FamilyLayout.objects.all()
    serializer_class = FamilyLayoutSerializer
    tree_path = 'family__tree'


class CustomFieldDefViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    queryset = CustomFieldDef.objects.all()
    serializer_class = CustomFieldDefSerializer


# ─────────────────────────────────────────────────────────────────────────────
# Enrichissement — fournisseurs externes
# ─────────────────────────────────────────────────────────────────────────────

#: Clé du géocodeur dans le coffre (« nominatim »), figée à l'import.
GEOCODER_KEY = Geocoder.key


def _credentials(request, provider_key: str) -> dict:
    """
    Clés d'API de l'utilisateur courant pour ce fournisseur, lues dans le coffre.

    Rien de la requête n'est lu (ni corps « credentials », ni en-tête) : une clé
    ne voyage plus avec chaque appel, le navigateur ne la détient plus.
    """
    return {
        row.field: row.value
        for row in ProviderCredential.objects.filter(user_email=request.user.email,
                                                     provider=provider_key)
        if row.value     # indéchiffrable ⇒ None (fields.py) : traité comme absent
    }


class ProviderCredentialView(APIView):
    """
    /api/provider-credentials/<provider>/ — le coffre de l'utilisateur courant.

      GET → {"<champ>_configured": true|false} pour chaque champ du fournisseur ;
            jamais la valeur, ni un extrait.
      PUT {"<champ>": "<valeur>"} → 204 ; chaîne vide ⇒ la clé est oubliée.

    Fournisseur inconnu, champ qui n'est pas le sien, ou valeur non textuelle → 400.
    Chacun ne lit et n'écrit que son propre coffre (clé = email du jeton).
    """

    def _fields(self, provider: str) -> list[str]:
        fields = credential_fields(provider)
        if fields is None:
            raise ValidationError({'provider': f'Fournisseur « {provider} » inconnu.'})
        return fields

    def _status(self, request, provider: str, fields: list[str]) -> dict:
        present = set(
            ProviderCredential.objects.filter(user_email=request.user.email, provider=provider)
            .values_list('field', flat=True)
        )
        return {f'{field}_configured': field in present for field in fields}

    @extend_schema(summary='État du coffre pour un fournisseur (jamais la valeur)')
    def get(self, request, provider):
        return Response(self._status(request, provider, self._fields(provider)))

    @extend_schema(summary='Déposer ou oublier une clé d’API (chaîne vide = oublier)')
    def put(self, request, provider):
        fields = self._fields(provider)
        data = request.data if isinstance(request.data, dict) else None
        if not data:
            raise ValidationError('Corps attendu : {"<champ>": "<valeur>"}.')
        unknown = [key for key in data if key not in fields]
        if unknown:
            raise ValidationError({'detail': f'Champ(s) inconnu(s) pour {provider} : '
                                             f'{", ".join(sorted(unknown))}.'})
        if any(not isinstance(value, str) for value in data.values()):
            raise ValidationError('Chaque valeur doit être une chaîne.')

        with transaction.atomic():
            for field, value in data.items():
                value = value.strip()
                if value:
                    ProviderCredential.objects.update_or_create(
                        user_email=request.user.email, provider=provider, field=field,
                        defaults={'value': value},
                    )
                else:
                    ProviderCredential.objects.filter(
                        user_email=request.user.email, provider=provider, field=field,
                    ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProviderListView(APIView):
    """
    GET /api/enrich/providers/ — sources disponibles.

    Indique pour chacune si une clé est nécessaire, laquelle, et comment l'obtenir :
    c'est ce qui permet à l'interface de construire son formulaire de clés toute seule.
    """

    @extend_schema(summary='Fournisseurs disponibles et clés attendues')
    def get(self, request):
        return Response(describe_all())


class ProviderSearchView(APIView):
    """
    POST /api/enrich/search/ — cherche une personne chez un fournisseur.

    Corps :
      {"provider": "wikitree", "tree": 1,
       "query": {"given_name": "Jean", "surname": "Dupont", "birth_year": 1875},
       "save": true}                            ← conserve les candidats pour tri ultérieur
    """

    @extend_schema(summary='Rechercher chez un fournisseur externe')
    def post(self, request):
        provider_key = request.data.get('provider')
        if not provider_key:
            raise ValidationError('Champ « provider » requis.')

        raw = request.data.get('query') or {}
        query = SearchQuery(
            given_name=raw.get('given_name', ''),
            surname=raw.get('surname', ''),
            birth_year=_int(raw.get('birth_year')),
            death_year=_int(raw.get('death_year')),
            place=raw.get('place', ''),
            text=raw.get('text', ''),
            limit=min(_int(raw.get('limit')) or 10, 50),
        )
        if not query.full_name:
            raise ValidationError('Précisez au moins un nom ou un texte à rechercher.')

        try:
            provider = get_provider(provider_key, _credentials(request, provider_key))
            results = provider.search(query)
        except ProviderError as exc:
            return Response({'detail': exc.message, 'provider': provider_key}, status=exc.status)

        tree = self._tree(request)
        if tree and request.data.get('save'):
            individual_id = request.data.get('individual')
            if individual_id and not Individual.objects.filter(pk=individual_id, tree=tree).exists():
                raise ValidationError('Cet individu n’appartient pas à l’arbre.')
            self._persist(tree, provider_key, results, individual_id)

        return Response({
            'provider': provider_key,
            'count': len(results),
            'results': [r.as_dict() for r in results],
        })

    def _tree(self, request) -> Tree | None:
        tree_id = request.data.get('tree')
        if not tree_id:
            return None
        tree = Tree.objects.filter(pk=tree_id, owner_email=request.user.email).first()
        if tree is None:
            raise PermissionDenied('Arbre inconnu ou non autorisé.')
        return tree

    def _persist(self, tree, provider_key, results, individual_id) -> None:
        for result in results:
            EnrichmentMatch.objects.update_or_create(
                tree=tree,
                provider=provider_key,
                external_id=result.external_id,
                defaults={
                    'individual_id': individual_id,
                    'external_url': result.url,
                    'payload': result.as_dict(),
                    'score': result.score,
                },
            )


class ProviderFetchView(APIView):
    """
    POST /api/enrich/fetch/ — fiche complète d'une personne, proches inclus.

    Corps : {"provider": "wikitree", "external_id": "Clemens-1"} — clés lues dans le coffre.
    """

    @extend_schema(summary='Consulter une fiche chez un fournisseur')
    def post(self, request):
        provider_key = request.data.get('provider')
        external_id = request.data.get('external_id')
        if not provider_key or not external_id:
            raise ValidationError('Champs « provider » et « external_id » requis.')

        try:
            provider = get_provider(provider_key, _credentials(request, provider_key))
            result = provider.fetch(external_id)
        except ProviderError as exc:
            return Response({'detail': exc.message, 'provider': provider_key}, status=exc.status)

        return Response(result.as_dict())


class ProviderImportView(APIView):
    """
    POST /api/enrich/import/ — verse une fiche externe dans l'arbre.

    Corps :
      {"provider": "wikitree", "external_id": "Clemens-1", "tree": 1,
       "target": 12,                ← individu à compléter (sinon un nouveau est créé)
       "with_relatives": true,      ← crée aussi parents/conjoints/enfants annoncés
       "with_photo": true}          ← télécharge le portrait dans la base

    Ne remplace jamais une valeur déjà saisie : l'import complète les trous.
    """

    @extend_schema(summary='Importer une fiche externe dans l’arbre')
    def post(self, request):
        provider_key = request.data.get('provider')
        external_id = request.data.get('external_id')
        tree_id = request.data.get('tree')
        if not (provider_key and external_id and tree_id):
            raise ValidationError('Champs « provider », « external_id » et « tree » requis.')

        tree = Tree.objects.filter(pk=tree_id, owner_email=request.user.email).first()
        if tree is None:
            raise PermissionDenied('Arbre inconnu ou non autorisé.')

        try:
            provider = get_provider(provider_key, _credentials(request, provider_key))
            result = provider.fetch(external_id)
        except ProviderError as exc:
            return Response({'detail': exc.message, 'provider': provider_key}, status=exc.status)

        with transaction.atomic():
            individual = self._resolve_target(request, tree, result)
            created_relatives = []
            if request.data.get('with_relatives'):
                created_relatives = self._import_relatives(tree, individual, result)
            if request.data.get('with_photo', True) and result.photo_url:
                self._import_photo(tree, individual, result)

            EnrichmentMatch.objects.update_or_create(
                tree=tree, provider=provider_key, external_id=external_id,
                defaults={
                    'individual': individual,
                    'external_url': result.url,
                    'payload': result.as_dict(),
                    'score': result.score,
                    'status': EnrichmentMatch.Status.IMPORTED,
                },
            )

        return Response({
            'individual': IndividualSerializer(individual).data,
            'relatives_created': created_relatives,
        }, status=status.HTTP_201_CREATED)

    def _resolve_target(self, request, tree, result):
        target_id = request.data.get('target')
        if target_id:
            individual = Individual.objects.filter(pk=target_id, tree=tree).first()
            if individual is None:
                raise ValidationError('Individu cible introuvable dans cet arbre.')
            _merge(individual, result)
            return individual
        return _create_individual(tree, result)

    def _import_relatives(self, tree, individual, result) -> list[dict]:
        """
        Crée les proches annoncés et les rattache par une famille.

        Les personnes déjà présentes (même nom, même année de naissance) sont
        réutilisées : sans cela, chaque import dupliquerait la moitié de l'arbre.
        """
        created = []
        parents, spouses, children = [], [], []

        for relative in result.relatives:
            person = _find_or_create_relative(tree, relative)
            if person is None:
                continue
            created.append({'id': person.pk, 'relation': relative.relation, 'name': relative.name})
            if relative.relation in ('FATHER', 'MOTHER'):
                parents.append(person)
            elif relative.relation == 'SPOUSE':
                spouses.append(person)
            elif relative.relation == 'CHILD':
                children.append(person)

        if parents:
            family = _family_of_children(tree, [individual]) or Family.objects.create(tree=tree)
            for parent in parents:
                FamilySpouse.objects.get_or_create(
                    family=family, individual=parent,
                    defaults={'role': _role_for(parent)},
                )
            FamilyChild.objects.get_or_create(family=family, individual=individual)

        if spouses or children:
            family = _family_of_spouse(tree, individual) or Family.objects.create(tree=tree)
            FamilySpouse.objects.get_or_create(
                family=family, individual=individual, defaults={'role': _role_for(individual)},
            )
            for spouse in spouses:
                FamilySpouse.objects.get_or_create(
                    family=family, individual=spouse, defaults={'role': _role_for(spouse)},
                )
            for child in children:
                FamilyChild.objects.get_or_create(family=family, individual=child)

        return created

    def _import_photo(self, tree, individual, result) -> None:
        try:
            response = requests.get(
                result.photo_url, timeout=15, stream=True,
                headers={'User-Agent': 'arbre-genealogique/1.0'},
            )
            response.raise_for_status()
        except requests.RequestException:
            # Une photo indisponible ne doit pas faire échouer l'import des données.
            return

        try:
            blob = self._read_capped(response)
        except requests.RequestException:
            return
        finally:
            close = getattr(response, 'close', None)
            if close:
                close()
        checksum = hashlib.sha256(blob).hexdigest()
        mime = response.headers.get('Content-Type', 'image/jpeg').split(';')[0]
        filename = result.photo_url.rsplit('/', 1)[-1][:250]

        # Déduplication par checksum : ne pas déposer dans storage une photo que
        # cet arbre possède déjà (get_or_create ignorerait 'defaults', mais le
        # blob aurait quand même été écrit et serait resté orphelin).
        existant = MediaObject.objects.filter(tree=tree, checksum=checksum).first()
        if existant is not None:
            media = existant
        else:
            try:
                storage_path = storage_client.upload_bytes(
                    blob, filename, mime, namespace=storage_client.namespace_for_tree(tree.pk),
                )
            except storage_client.StorageClientError:
                # Même politique que pour un téléchargement échoué : une photo
                # indisponible ne doit pas faire échouer l'import des données.
                return
            media, _ = MediaObject.objects.get_or_create(
                tree=tree,
                checksum=checksum,
                defaults={
                    'title': result.full_name,
                    'storage_path': storage_path,
                    'mime': mime,
                    'size': len(blob),
                    'filename': filename,
                    'provider': result.provider,
                    'attribution': result.url,
                },
            )
        if not individual.media_links.filter(media=media).exists():
            MediaLink.objects.create(
                media=media,
                individual=individual,
                is_primary=not individual.media_links.filter(is_primary=True).exists(),
            )

    @staticmethod
    def _read_capped(response) -> bytes:
        """Octets du portrait, sans jamais en lire plus que la limite + 1.

        Taille annoncée (Content-Length) au-delà de la limite : 413 sans rien
        lire. Taille inconnue ou fausse : lecture par morceaux, 413 dès que la
        limite est dépassée. Levée dans le `transaction.atomic()` de `post`,
        l'erreur annule tout l'import : rien n'est créé, rien ne part vers storage.
        """
        max_bytes = limits.media_max_bytes()
        try:
            annonce = int(response.headers.get('Content-Length') or -1)
        except (TypeError, ValueError):
            annonce = -1
        if annonce > max_bytes:
            raise limits.MediaTooLarge()
        morceaux, total = [], 0
        for morceau in response.iter_content(chunk_size=65536):
            total += len(morceau)
            if total > max_bytes:
                raise limits.MediaTooLarge()
            morceaux.append(morceau)
        return b''.join(morceaux)


class EnrichmentMatchViewSet(OwnedTreeMixin, viewsets.ModelViewSet):
    """Candidats conservés : à examiner, acceptés ou rejetés."""

    queryset = EnrichmentMatch.objects.all()
    serializer_class = EnrichmentMatchSerializer


class ImportJobViewSet(OwnedTreeMixin, viewsets.ReadOnlyModelViewSet):
    queryset = ImportJob.objects.all()
    serializer_class = ImportJobSerializer


# ─────────────────────────────────────────────────────────────────────────────
# Relations — tout passe par la famille, comme en GEDCOM
# ─────────────────────────────────────────────────────────────────────────────

def _person_ref(individual: Individual, link_id: int, **extra) -> dict:
    """Une personne telle qu'elle apparaît dans une liste de proches."""
    return {
        'id': individual.pk,
        'name': str(individual),
        'sex': individual.sex,
        'is_living': individual.is_living,
        'link': link_id,  # identifiant du lien, pour le modifier ou le supprimer
        **extra,
    }


def describe_relations(individual: Individual) -> dict:
    """
    Toutes les relations d'une personne, groupées par famille.

    Les parents ne sont pas un champ : ce sont les conjoints de la famille où la
    personne est enfant. La fratrie, les autres enfants de cette même famille.
    Cette structure est ce qui permet remariages, demi-frères et adoption.
    """
    parent_families = []
    for link in individual.families_as_child.select_related('family'):
        family = link.family
        parent_families.append({
            'family': family.pk,
            'union_type': family.union_type,
            'link': link.pk,          # le lien enfant de *cette* personne
            'pedigree': link.pedigree,
            'status': link.status,
            'parents': [
                _person_ref(s.individual, s.pk, role=s.role)
                for s in family.spouses.select_related('individual')
            ],
            'siblings': [
                _person_ref(c.individual, c.pk, pedigree=c.pedigree)
                for c in family.children.select_related('individual')
                if c.individual_id != individual.pk
            ],
        })

    spouse_families = []
    for link in individual.families_as_spouse.select_related('family'):
        family = link.family
        spouse_families.append({
            'family': family.pk,
            'union_type': family.union_type,
            'link': link.pk,
            'role': link.role,
            'spouses': [
                _person_ref(s.individual, s.pk, role=s.role)
                for s in family.spouses.select_related('individual')
                if s.individual_id != individual.pk
            ],
            'children': [
                _person_ref(c.individual, c.pk, pedigree=c.pedigree)
                for c in family.children.select_related('individual')
            ],
            # Début et fin de l'union (MARR, DIV…) sont des événements de la famille.
            'events': EventSerializer(
                family.events.select_related('place'), many=True,
            ).data,
        })

    return {
        'individual': individual.pk,
        'parent_families': parent_families,
        'spouse_families': spouse_families,
    }


def _family_as_child(individual: Individual, create: bool = False) -> Family | None:
    """Famille où la personne est enfant — celle qui porte ses parents et sa fratrie."""
    link = individual.families_as_child.select_related('family').first()
    if link:
        return link.family
    if not create:
        return None

    family = Family.objects.create(tree=individual.tree)
    FamilyChild.objects.create(family=family, individual=individual)
    return family


def _family_as_spouse(individual: Individual, create: bool = False) -> Family | None:
    """Famille où la personne est conjoint — celle qui porte son union et ses enfants."""
    link = individual.families_as_spouse.select_related('family').first()
    if link:
        return link.family
    if not create:
        return None

    family = Family.objects.create(tree=individual.tree)
    FamilySpouse.objects.create(family=family, individual=individual, role=_role_for(individual))
    return family


def _family_for_new_spouse(individual: Individual, other: Individual) -> Family:
    """
    Famille qui accueille un conjoint ajouté : jamais l'union d'un autre couple.

    Une union où la personne a déjà un conjoint est celle d'un autre couple : y
    verser le nouveau conjoint en ferait le parent des enfants de cette union (un
    remariage donnait trois « parents » aux enfants du premier lit). On reprend
    donc l'union déjà commune aux deux, sinon une union où la personne est seule
    (parent isolé : le conjoint vient la compléter), sinon une nouvelle famille.
    """
    alone = None
    for link in individual.families_as_spouse.select_related('family'):
        others = {s.individual_id for s in link.family.spouses.all()} - {individual.pk}
        if other.pk in others:
            return link.family
        if not others and alone is None:
            alone = link.family
    if alone is not None:
        return alone

    family = Family.objects.create(tree=individual.tree)
    FamilySpouse.objects.create(family=family, individual=individual, role=_role_for(individual))
    return family


def link_relative(
    individual: Individual,
    other: Individual,
    relation: str,
    pedigree: str | None = None,
) -> Family:
    """
    Rattache `other` à `individual`, en créant au besoin la famille qui porte le lien.

    C'est là que se niche la subtilité que l'interface n'a pas à connaître : un
    parent s'ajoute à la famille où la personne est *enfant*, un enfant à celle où
    elle est *conjoint*. Deux familles différentes, selon le sens du lien.
    """
    if relation in ('PARENT', 'SIBLING'):
        family = _family_as_child(individual, create=True)
    elif relation == 'SPOUSE':
        family = _family_for_new_spouse(individual, other)
    else:  # CHILD
        family = _family_as_spouse(individual, create=True)

    if relation == 'PARENT':
        FamilySpouse.objects.get_or_create(
            family=family, individual=other, defaults={'role': _role_for(other)},
        )
    elif relation == 'SPOUSE':
        FamilySpouse.objects.get_or_create(
            family=family, individual=other, defaults={'role': _role_for(other)},
        )
    else:  # CHILD, SIBLING
        FamilyChild.objects.get_or_create(
            family=family,
            individual=other,
            defaults={
                'pedigree': pedigree if pedigree in Pedigree.values else Pedigree.BIRTH,
                'order': family.children.count(),
            },
        )

    return family


# ─────────────────────────────────────────────────────────────────────────────
# Fusion d'une fiche externe dans nos modèles
# ─────────────────────────────────────────────────────────────────────────────

def _create_individual(tree: Tree, result) -> Individual:
    individual = Individual.objects.create(
        tree=tree,
        sex=result.sex if result.sex in Sex.values else Sex.UNKNOWN,
        note=result.description,
    )
    PersonalName.objects.create(
        individual=individual,
        givn=result.given_name,
        surn=result.surname,
        is_primary=True,
    )
    _add_event(tree, individual, EventTag.BIRT, result.birth_date, result.birth_place)
    _add_event(tree, individual, EventTag.DEAT, result.death_date, result.death_place)
    if result.occupation:
        Event.objects.create(
            tree=tree, individual=individual, tag=EventTag.OCCU,
            value=result.occupation, category=category_for(EventTag.OCCU),
        )
    # Un lieu de décès sans date crée lui aussi l'événement DEAT (_add_event) :
    # la personne est décédée dans les deux cas.
    if result.death_date or result.death_place:
        individual.is_living = False
        individual.save(update_fields=['is_living'])
    return individual


def _merge(individual: Individual, result) -> None:
    """Complète un individu existant sans écraser ce qui est déjà renseigné."""
    changed = []
    if individual.sex in ('', Sex.UNKNOWN) and result.sex in Sex.values:
        individual.sex = result.sex
        changed.append('sex')
    if not individual.note and result.description:
        individual.note = result.description
        changed.append('note')

    name = individual.names.filter(is_primary=True).first()
    if name is None and (result.given_name or result.surname):
        PersonalName.objects.create(
            individual=individual, givn=result.given_name, surn=result.surname, is_primary=True,
        )
    elif name:
        fields = []
        if not name.givn and result.given_name:
            name.givn = result.given_name
            fields.append('givn')
        if not name.surn and result.surname:
            name.surn = result.surname
            fields.append('surn')
        if fields:
            name.save(update_fields=fields)

    tree = individual.tree
    if not individual.events.filter(tag=EventTag.BIRT).exists():
        _add_event(tree, individual, EventTag.BIRT, result.birth_date, result.birth_place)
    if not individual.events.filter(tag=EventTag.DEAT).exists():
        _add_event(tree, individual, EventTag.DEAT, result.death_date, result.death_place)
        if result.death_date or result.death_place:
            individual.is_living = False
            changed.append('is_living')

    if changed:
        individual.save(update_fields=changed)


def _add_event(tree, individual, tag, date_raw: str, place_name: str = '') -> None:
    if not date_raw and not place_name:
        return

    place = None
    if place_name:
        place, _ = Place.objects.get_or_create(
            tree=tree,
            name=place_name[:300],
            defaults={'hierarchy': [p.strip() for p in place_name.split(',') if p.strip()]},
        )

    parsed = parse_date(_normalize_date(date_raw))
    Event.objects.create(
        tree=tree,
        individual=individual,
        tag=tag,
        place=place,
        category=category_for(tag),
        **parsed.as_fields(),
    )


def _normalize_date(value: str) -> str:
    """
    Les fournisseurs livrent « 1875-03-12 », « 1875-03 » ou déjà du GEDCOM.
    On ramène l'ISO vers la forme GEDCOM, seule comprise par le parseur.
    """
    if not value:
        return ''
    parts = value.split('-')
    months = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']
    try:
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            year, month, day = (int(p) for p in parts)
            return f'{day} {months[month - 1]} {year}'
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            year, month = (int(p) for p in parts)
            return f'{months[month - 1]} {year}'
    except (ValueError, IndexError):
        return value
    return value


def _find_or_create_relative(tree: Tree, relative) -> Individual | None:
    from .providers.base import extract_year, split_name

    given, surname = split_name(relative.name)
    if not (given or surname):
        return None

    birth_year = extract_year(relative.birth_date)
    candidates = Individual.objects.filter(
        tree=tree, names__givn__iexact=given, names__surn__iexact=surname,
    ).distinct()

    for candidate in candidates:
        if birth_year is None:
            return candidate
        birth = candidate.events.filter(tag=EventTag.BIRT).first()
        if birth and birth.date_start and birth.date_start.year == birth_year:
            return candidate
        if birth is None:
            return candidate

    individual = Individual.objects.create(
        tree=tree,
        sex=relative.sex if relative.sex in Sex.values else Sex.UNKNOWN,
        is_living=not relative.death_date,
    )
    PersonalName.objects.create(individual=individual, givn=given, surn=surname, is_primary=True)
    _add_event(tree, individual, EventTag.BIRT, _normalize_date(relative.birth_date))
    _add_event(tree, individual, EventTag.DEAT, _normalize_date(relative.death_date))
    return individual


def _family_of_children(tree: Tree, children: list[Individual]) -> Family | None:
    """Famille dans laquelle ces individus sont déjà enfants (pour y greffer les parents)."""
    for child in children:
        link = child.families_as_child.select_related('family').first()
        if link:
            return link.family
    return None


def _family_of_spouse(tree: Tree, individual: Individual) -> Family | None:
    link = individual.families_as_spouse.select_related('family').first()
    return link.family if link else None


def _role_for(individual: Individual) -> str:
    return {
        Sex.MALE: SpouseRole.HUSBAND,
        Sex.FEMALE: SpouseRole.WIFE,
    }.get(individual.sex, SpouseRole.PARTNER)


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
