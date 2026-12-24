from django.shortcuts import render, redirect, get_object_or_404
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView, FormView, TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.urls import reverse_lazy
from django.db.models import Q
from django.utils import timezone
from django.conf import settings
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from kombu.exceptions import OperationalError

from . import adcs
from .models import AdcsPreview, AdcsSync, Certificate
from .forms import ManualCertificateForm, CSVImportForm, DomainScanForm, BulkScanForm, AdcsLoginForm
from .tasks import sync_adcs
from .utils import CertificateScanner, save_scan_result


class CertificateListView(LoginRequiredMixin, ListView):
    model = Certificate
    template_name = 'certificates/certificate_list.html'
    context_object_name = 'certificates'
    paginate_by = 20
    
    def get_paginate_by(self, queryset):
        """Gérer le nombre d'éléments par page"""
        return self.request.GET.get('per_page', self.paginate_by)
    
    def get_queryset(self):
        # Exclure les certificats archivés par défaut
        queryset = Certificate.objects.filter(archived=False)
        
        # Filtre par statut
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        # Filtre par environnement
        environment = self.request.GET.get('environment')
        if environment:
            queryset = queryset.filter(environment=environment)
        
        # Filtre par émetteur
        issuer = self.request.GET.get('issuer')
        if issuer:
            queryset = queryset.filter(issuer__icontains=issuer)
        
        # Filtre par jours restants (utilise le champ DB pour performance)
        days = self.request.GET.get('days')
        if days:
            try:
                if days == 'expired':
                    queryset = queryset.filter(days_remaining__lt=0)
                elif days == 'critical':
                    queryset = queryset.filter(days_remaining__gte=0, days_remaining__lte=7)
                elif days == 'warning':
                    queryset = queryset.filter(days_remaining__gt=7, days_remaining__lte=30)
                elif days == 'safe':
                    queryset = queryset.filter(days_remaining__gt=30)
                else:
                    days_int = int(days)
                    queryset = queryset.filter(days_remaining=days_int)
            except ValueError:
                pass
        
        # Filtre par date d'expiration
        expiration_date = self.request.GET.get('expiration_date')
        if expiration_date:
            try:
                from datetime import datetime
                date_obj = datetime.strptime(expiration_date, '%Y-%m-%d').date()
                queryset = queryset.filter(valid_until=date_obj)
            except ValueError:
                pass
        
        # Filtre par période d'expiration
        expiration_period = self.request.GET.get('expiration_period')
        if expiration_period:
            today = timezone.now().date()
            if expiration_period == 'today':
                queryset = queryset.filter(valid_until=today)
            elif expiration_period == 'week':
                from datetime import timedelta
                week_end = today + timedelta(days=7)
                queryset = queryset.filter(valid_until__range=[today, week_end])
            elif expiration_period == 'month':
                from datetime import timedelta
                month_end = today + timedelta(days=30)
                queryset = queryset.filter(valid_until__range=[today, month_end])
            elif expiration_period == 'quarter':
                from datetime import timedelta
                quarter_end = today + timedelta(days=90)
                queryset = queryset.filter(valid_until__range=[today, quarter_end])
        
        # Recherche générale
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(common_name__icontains=search) | Q(issuer__icontains=search) | Q(template_name__icontains=search)
            )
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Comme la liste : sans les certificats archivés
        visible = Certificate.objects.filter(archived=False)
        context['stats'] = {
            'total': visible.count(),
            'active': visible.filter(status='active').count(),
            'expiring_soon': visible.filter(status='expiring_soon').count(),
            'expired': visible.filter(status='expired').count(),
        }
        return context


class CertificateDetailView(LoginRequiredMixin, DetailView):
    model = Certificate
    template_name = 'certificates/certificate_detail.html'
    context_object_name = 'certificate'


class ManualCertificateCreateView(LoginRequiredMixin, CreateView):
    model = Certificate
    form_class = ManualCertificateForm
    template_name = 'certificates/certificate_form_manual.html'
    success_url = reverse_lazy('certificates:list')
    
    def form_valid(self, form):
        form.instance.created_by = self.request.user if self.request.user.is_authenticated else None
        messages.success(self.request, f'Certificat {form.instance.common_name} créé!')
        return super().form_valid(form)


class CSVImportView(LoginRequiredMixin, FormView):
    template_name = 'certificates/certificate_import_csv.html'
    form_class = CSVImportForm
    success_url = reverse_lazy('certificates:list')
    
    def post(self, request, *args, **kwargs):
        # Si c'est une confirmation, ne pas valider le formulaire (pas de fichier)
        if 'confirm' in request.POST:
            return self.handle_confirmation()
        # Sinon, traiter normalement (preview)
        return super().post(request, *args, **kwargs)
    
    def handle_confirmation(self):
        """Gérer la confirmation de l'import depuis la session avec gestion intelligente"""
        from datetime import datetime
        from django.utils import timezone as django_timezone
        from django.db import transaction
        
        analysis_results = self.request.session.get('csv_analysis_results', [])
        
        if not analysis_results:
            messages.error(self.request, 'Aucune donnée à importer. Veuillez recommencer l\'upload.')
            return redirect('certificates:import_csv')
        
        created_count, updated_count, ignored_count, archived_count, error_count = 0, 0, 0, 0, 0
        
        # Utiliser une transaction atomique
        with transaction.atomic():
            for result in analysis_results:
                action = result.get('action')
                csv_data = result.get('csv_data', {})
                existing_cert = result.get('existing_cert')
                
                # Ignorer les erreurs et doublons
                if action == 'error':
                    error_count += 1
                    continue
                
                if action == 'duplicate':
                    ignored_count += 1
                    continue
                
                try:
                    # Reconvertir la date ISO string en date
                    valid_until = csv_data.get('valid_until')
                    if valid_until and isinstance(valid_until, str):
                        naive_dt = datetime.fromisoformat(valid_until)
                        valid_until = naive_dt.date()
                    
                    # Préparer les données du certificat
                    cert_defaults = {
                        'issuer': csv_data.get('issuer', ''),
                        'valid_until': valid_until,
                        'key_usage': csv_data.get('key_usage'),
                        'friendly_name': csv_data.get('friendly_name'),
                        'template_name': csv_data.get('template_name'),
                        'environment': csv_data.get('environment'),
                        'import_method': 'csv',
                        'needs_enrichment': self.request.session.get('csv_auto_enrich', False),
                        'created_by': self.request.user if self.request.user.is_authenticated else None,
                    }
                    
                    # Action: NOUVEAU - créer directement
                    if action == 'new':
                        Certificate.objects.create(
                            common_name=csv_data['common_name'],
                            **cert_defaults
                        )
                        created_count += 1
                    
                    # Action: MISE À JOUR - archiver l'ancien, créer le nouveau
                    elif action == 'update':
                        if existing_cert and existing_cert.get('id'):
                            # Archiver l'ancien certificat
                            old_cert = Certificate.objects.get(id=existing_cert['id'])
                            old_cert.archived = True
                            old_cert.archived_at = django_timezone.now()
                            old_cert.archived_reason = f"Remplacé par certificat plus récent (exp: {valid_until.strftime('%d/%m/%Y')})"
                            old_cert.save()
                            archived_count += 1
                        
                        # Créer le nouveau certificat
                        Certificate.objects.create(
                            common_name=csv_data['common_name'],
                            **cert_defaults
                        )
                        updated_count += 1
                    
                    # Action: CONFLIT - pour l'instant, ignorer (peut être amélioré)
                    elif action == 'conflict':
                        # Option future: laisser l'utilisateur décider
                        # Pour l'instant, on ignore les versions antérieures
                        ignored_count += 1
                        
                except Exception as e:
                    error_count += 1
                    print(f"Erreur import CSV - {csv_data.get('common_name', 'Unknown')}: {str(e)}")
        
        # Nettoyer la session
        for key in ['csv_analysis_results', 'csv_analysis_summary', 'csv_auto_enrich']:
            if key in self.request.session:
                del self.request.session[key]
        
        # Messages selon le résultat
        message_parts = []
        if created_count > 0:
            message_parts.append(f"{created_count} nouveau(x)")
        if updated_count > 0:
            message_parts.append(f"{updated_count} mis à jour")
        if archived_count > 0:
            message_parts.append(f"{archived_count} archivé(s)")
        if ignored_count > 0:
            message_parts.append(f"{ignored_count} ignoré(s)")
        if error_count > 0:
            message_parts.append(f"{error_count} erreur(s)")
        
        if error_count > 0 and created_count == 0 and updated_count == 0:
            messages.error(self.request, f'❌ Import échoué: {", ".join(message_parts)}')
        elif error_count > 0 or ignored_count > 0:
            messages.warning(self.request, f'⚠️ Import partiel: {", ".join(message_parts)}')
        else:
            messages.success(self.request, f'✅ Import réussi: {", ".join(message_parts)}')
        
        return redirect(self.success_url)
    
    def form_valid(self, form):
        # Gérer uniquement le preview ici
        from .csv_analyzer import CSVAnalyzer
        
        certificates_data = form.parse_csv()
        
        # Analyser les certificats avec détection intelligente
        analyzer = CSVAnalyzer()
        analysis_result = analyzer.analyze_batch(certificates_data)
        
        # Convertir les dates en chaînes pour la sérialisation JSON
        serializable_results = []
        for result in analysis_result['results']:
            serializable_result = result.copy()
            
            # Convertir les dates du CSV
            if 'csv_data' in serializable_result and serializable_result['csv_data']:
                csv_copy = serializable_result['csv_data'].copy()
                if 'valid_until' in csv_copy and csv_copy['valid_until']:
                    csv_copy['valid_until'] = csv_copy['valid_until'].isoformat()
                serializable_result['csv_data'] = csv_copy
            
            # Convertir les dates du certificat existant
            if 'existing_cert' in serializable_result and serializable_result['existing_cert']:
                existing_copy = serializable_result['existing_cert'].copy()
                if 'valid_until' in existing_copy and existing_copy['valid_until']:
                    existing_copy['valid_until'] = existing_copy['valid_until'].isoformat()
                if 'created_at' in existing_copy and existing_copy['created_at']:
                    existing_copy['created_at'] = existing_copy['created_at'].isoformat()
                serializable_result['existing_cert'] = existing_copy
            
            serializable_results.append(serializable_result)
        
        # Stocker en session pour la confirmation
        self.request.session['csv_analysis_results'] = serializable_results
        self.request.session['csv_analysis_summary'] = analysis_result['summary']
        self.request.session['csv_auto_enrich'] = form.cleaned_data.get('auto_enrich', False)
        
        # Créer le contexte avec l'analyse
        context = self.get_context_data(
            form=form,
            analysis_results=analysis_result['results'],
            analysis_summary=analysis_result['summary'],
            analyzer=analyzer,
            preview_mode=True
        )
        
        return self.render_to_response(context)


class DomainScanView(LoginRequiredMixin, FormView):
    template_name = 'certificates/certificate_scan_domain.html'
    form_class = DomainScanForm
    success_url = reverse_lazy('certificates:list')
    
    def form_valid(self, form):
        scanner = CertificateScanner(
            timeout=form.cleaned_data['timeout'],
            verify_ssl=form.cleaned_data['verify_ssl']
        )
        result = scanner.scan_host(form.cleaned_data['hostname'], form.cleaned_data['port'])
        
        if not result.get('success'):
            messages.error(self.request, f"Échec: {result.get('error')}")
            return self.form_invalid(form)
        
        if 'preview' in self.request.POST:
            return self.render_to_response(
                self.get_context_data(form=form, scan_result=result, preview_mode=True)
            )
        
        if 'confirm' in self.request.POST:
            try:
                cert, created = save_scan_result(result, {
                    'import_method': 'scan',
                    'scan_port': form.cleaned_data['port'],
                    'last_scanned': timezone.now(),
                    'environment': form.cleaned_data.get('environment'),
                    'notes': form.cleaned_data.get('notes'),
                    'created_by': self.request.user if self.request.user.is_authenticated else None,
                })
                
                messages.success(self.request, f'Certificat {cert.common_name} {"créé" if created else "màj"}!')
                return redirect('certificates:detail', pk=cert.pk)
            except Exception as e:
                messages.error(self.request, f"Erreur: {e}")
                return self.form_invalid(form)
        
        return self.render_to_response(
            self.get_context_data(form=form, scan_result=result, preview_mode=True)
        )


class BulkScanView(LoginRequiredMixin, FormView):
    template_name = 'certificates/certificate_scan_bulk.html'
    form_class = BulkScanForm
    success_url = reverse_lazy('certificates:list')
    
    def form_valid(self, form):
        scanner = CertificateScanner(timeout=5, verify_ssl=False)
        results = scanner.scan_multiple_hosts(
            form.cleaned_data['hostnames'],
            form.cleaned_data['port']
        )
        
        if 'preview' in self.request.POST:
            return self.render_to_response(
                self.get_context_data(form=form, scan_results=results, preview_mode=True)
            )
        
        if 'confirm' in self.request.POST:
            created_count, updated_count, error_count = 0, 0, 0
            
            for result in results:
                if not result.get('success'):
                    error_count += 1
                    continue
                
                try:
                    cert, created = save_scan_result(result, {
                        'import_method': 'scan',
                        'scan_port': form.cleaned_data['port'],
                        'last_scanned': timezone.now(),
                        'environment': form.cleaned_data.get('environment'),
                        'created_by': self.request.user if self.request.user.is_authenticated else None,
                    })
                    
                    if created:
                        created_count += 1
                    else:
                        updated_count += 1
                except:
                    error_count += 1
            
            messages.success(self.request, f'Scan: {created_count} créés, {updated_count} màj, {error_count} erreurs')
            return redirect(self.success_url)
        
        return self.render_to_response(
            self.get_context_data(form=form, scan_results=results, preview_mode=True)
        )


class ImportChoiceView(LoginRequiredMixin, TemplateView):
    template_name = 'certificates/import_choice.html'


class AdcsSyncView(LoginRequiredMixin, TemplateView):
    """État de la synchronisation AD CS et lancement manuel (exécution par Celery)"""
    template_name = 'certificates/adcs_sync.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['configured'] = adcs.is_configured()
        context['adcs_url'] = settings.ADCS_URL
        context['runs'] = AdcsSync.objects.all()[:10]
        context['running'] = AdcsSync.objects.filter(
            status='running', started_at__gte=timezone.now() - adcs.STALE_AFTER).exists()
        return context
    
    def post(self, request):
        if not adcs.is_configured():
            messages.error(request, "AD CS n'est pas configuré")
            return redirect('certificates:adcs_sync')
        try:
            sync_adcs.apply_async(retry=False, ignore_result=True)
            messages.success(request, 'Synchronisation lancée. Actualisez la page pour suivre son avancement.')
        except OperationalError:
            messages.error(request, 'Impossible de lancer la synchronisation : Redis est injoignable')
        return redirect('certificates:adcs_sync')


@method_decorator(sensitive_post_parameters('password'), name='dispatch')
class AdcsConnectView(LoginRequiredMixin, FormView):
    """Étape 1 : saisie du compte, puis lecture d'AD CS en arrière-plan"""
    template_name = 'certificates/adcs_connect.html'
    form_class = AdcsLoginForm
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['adcs_url'] = settings.ADCS_URL
        context['insecure_page'] = not self.request.is_secure()
        return context
    
    def form_valid(self, form):
        adcs.start_preview(self.request.user, form.cleaned_data['username'], form.cleaned_data['password'])
        return redirect('certificates:adcs_preview')


class AdcsPreviewView(LoginRequiredMixin, TemplateView):
    """Étapes 2 et 3 : attente de la lecture, aperçu, puis import de la sélection"""
    template_name = 'certificates/adcs_preview.html'
    
    def get_preview(self):
        preview = AdcsPreview.objects.filter(created_by=self.request.user).first()
        # Lecture interrompue, par exemple par un redémarrage du serveur
        if preview and preview.status == 'running' and (
                timezone.now() - preview.created_at > adcs.PREVIEW_STALE_AFTER):
            preview.status, preview.message = 'failed', 'Lecture interrompue : recommencez'
            preview.save()
        return preview
    
    def get(self, request, *args, **kwargs):
        preview = self.get_preview()
        if preview is None:
            return redirect('certificates:adcs_connect')
        context = {'preview': preview}
        if preview.status == 'ready':
            context['rows'] = adcs.preview_rows(preview)
            context['already'] = Certificate.objects.filter(adcs_requests__isnull=False).distinct().count()
        return self.render_to_response(self.get_context_data(**context))
    
    def post(self, request):
        preview = self.get_preview()
        if preview is None or preview.status != 'ready':
            messages.error(request, "Aucun aperçu à importer : recommencez la connexion")
            return redirect('certificates:adcs_connect')
        selected = {int(v) for v in request.POST.getlist('request_id') if v.isdecimal()}
        run = adcs.import_preview(preview, selected)
        if run is None:
            messages.warning(request, 'Une synchronisation est en cours : réessayez dans quelques minutes')
            return redirect('certificates:adcs_preview')
        if run.status == 'failed':
            messages.error(request, run.message)
            return redirect('certificates:adcs_preview')
        messages.success(request, f'Import terminé : {run.summary}')
        return redirect('certificates:adcs_sync')


class CertificateUpdateView(LoginRequiredMixin, UpdateView):
    model = Certificate
    form_class = ManualCertificateForm
    template_name = 'certificates/certificate_form_manual.html'
    
    def get_success_url(self):
        return reverse_lazy('certificates:detail', kwargs={'pk': self.object.pk})
    
    def form_valid(self, form):
        messages.success(self.request, 'Certificat mis à jour!')
        return super().form_valid(form)


class CertificateDeleteView(LoginRequiredMixin, DeleteView):
    model = Certificate
    template_name = 'certificates/certificate_confirm_delete.html'
    success_url = reverse_lazy('certificates:list')
    
    def delete(self, request, *args, **kwargs):
        messages.success(self.request, 'Certificat supprimé!')
        return super().delete(request, *args, **kwargs)

