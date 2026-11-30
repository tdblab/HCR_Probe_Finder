"""Build gene / transcript tables from an NCBI datasets zip that has only the genome and the GTF
(no rna.fna or cds_from_genomic.fna). Same output as prep_mrna.py, so the later steps are unchanged.

Usage: python prep_gtf.py <species_code> <ncbi_dataset.zip>

Each transcript is rebuilt by joining its exons (reverse-complemented on the minus strand). Its CDS is rebuilt the
same way from the CDS and stop_codon lines, then located inside the mRNA. Isoforms whose CDS cannot be found exactly
inside their mRNA are kept as CDS-only (cds=(0,len), utr=False).
Writes <sp>_genes.pkl (protein-coding genes) and <sp>_bg.pkl (every transcript, coding or not, by gene).
"""
import sys, re, zipfile, pickle, collections, io, time

sp, zpath = sys.argv[1], sys.argv[2]
z = zipfile.ZipFile(zpath)
names = z.namelist()
acc = sorted({m.group(1) for n in names for m in [re.search(r'data/(GCF_[^/]+)/', n)] if m})[0]
fna = next(n for n in names if n.startswith(f'ncbi_dataset/data/{acc}/') and n.endswith('_genomic.fna'))
t0 = time.time()
COMP = str.maketrans('ACGTN', 'TGCAN')

def attrs(s):
    d = collections.defaultdict(list)
    for k, v in re.findall(r'(\w+) "([^"]*)"', s): d[k].append(v)
    return d

genes, gene_of = {}, {}                     # GeneID -> info; GTF gene_id -> GeneID
tx = {}                                     # transcript_id -> dict(gene, seqid, strand, exons, cds, prot, pid, var, partial)
with z.open(f'ncbi_dataset/data/{acc}/genomic.gtf') as fh:
    for raw in io.TextIOWrapper(fh, encoding='utf-8'):
        if raw.startswith('#'): continue
        f = raw.rstrip('\n').split('\t')
        if len(f) < 9: continue
        typ = f[2]
        if typ not in ('gene', 'transcript', 'exon', 'CDS', 'stop_codon'): continue
        a = attrs(f[8])
        if typ == 'gene':
            gid = next((x.split(':', 1)[1] for x in a['db_xref'] if x.startswith('GeneID:')), a['gene_id'][0])
            gene_of[a['gene_id'][0]] = gid
            if gid in genes: continue
            genes[gid] = dict(gid=gid, sym=(a.get('gene') or a['gene_id'])[0], desc=(a.get('description') or [''])[0],
                              syn=a.get('gene_synonym', []), xref=[x for x in a['db_xref'] if not x.startswith('GeneID:')],
                              biotype=(a.get('gene_biotype') or [''])[0], locus=(a.get('locus_tag') or [''])[0], seqid=f[0])
            continue
        tid = (a.get('transcript_id') or [''])[0]
        if not tid: continue
        t = tx.get(tid)
        if t is None:
            t = tx[tid] = dict(gene=gene_of.get(a['gene_id'][0], a['gene_id'][0]), seqid=f[0], strand=f[6], exons=[], cds=[],
                               prot='', pid='', var='', partial=False)
        if f[0] != t['seqid']: continue                      # keep one copy of a transcript placed twice
        if typ == 'transcript':
            var = re.search(r'transcript variant (\S+?)(?:,|$)', (a.get('product') or [''])[0])
            t['var'] = var.group(1) if var else ''         # (a transcript's own "partial" flag only means its ends are unknown)
        elif typ == 'exon':
            t['exons'].append((int(f[3]) - 1, int(f[4])))
        else:
            t['cds'].append((int(f[3]) - 1, int(f[4])))
            if typ == 'CDS':
                t['pid'] = t['pid'] or (a.get('protein_id') or [''])[0]
                t['prot'] = t['prot'] or (a.get('product') or [''])[0]
                t['partial'] = t['partial'] or (a.get('partial') or [''])[0] == 'true'
print(sp, acc, 'GTF:', len(genes), 'genes', len(tx), 'transcripts', sum(1 for t in tx.values() if t['cds']), 'coding',
      f'{time.time() - t0:.0f}s', flush=True)

genome = {}
with z.open(fna) as fh:
    h = None; buf = []
    for line in io.TextIOWrapper(fh, encoding='utf-8'):
        if line.startswith('>'):
            if h: genome[h] = ''.join(buf).upper()
            h = line[1:].split()[0]; buf = []
        else: buf.append(line.strip())
    if h: genome[h] = ''.join(buf).upper()
print(sp, 'genome:', len(genome), 'sequences', f'{sum(map(len, genome.values())) / 1e6:.0f} Mb', f'{time.time() - t0:.0f}s', flush=True)

def splice(seqid, strand, parts):
    g = genome[seqid]; parts = sorted(set(parts))
    merged = []
    for a, b in parts:                                    # CDS and stop codon touch: merge them
        if merged and a <= merged[-1][1]: merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else: merged.append((a, b))
    s = ''.join(g[a:b] for a, b in merged)
    return s.translate(COMP)[::-1] if strand == '-' else s

bg = collections.defaultdict(list); iso = collections.defaultdict(list); stat = collections.Counter()
for tid, t in tx.items():
    if not t['exons'] or t['seqid'] not in genome: stat['no exons or sequence'] += 1; continue
    s = splice(t['seqid'], t['strand'], t['exons'])
    bg[t['gene']].append(s)
    if not t['cds'] or not t['pid']: continue
    c = splice(t['seqid'], t['strand'], t['cds'])
    il = re.search(r'isoform (\S+)$', t['prot'])
    rec = dict(tid=tid, pid=t['pid'], prot=t['prot'], partial=t['partial'], var=t['var'], iso=il.group(1) if il else '')
    p = s.find(c)
    if p >= 0:
        rec.update(seq=s, cds=(p, p + len(c)), utr=True); stat['CDS located in mRNA'] += 1
    else:
        rec.update(seq=c, cds=(0, len(c)), utr=False); stat['CDS not found in mRNA (CDS only)'] += 1
    iso[t['gene']].append(rec)
del genome

rt = {gid for gid, g in genes.items() if 'readthrough' in g['desc'].lower()}
for gid in rt: bg.pop(gid, None); iso.pop(gid, None)
stat['readthrough genes left out'] = len(rt)
out = []
for gid, isos in iso.items():
    info = genes.get(gid, dict(gid=gid, sym=gid, desc='', syn=[], xref=[], biotype='', locus=''))
    seen = {}; keep = []
    for r in isos:
        if r['seq'] in seen: seen[r['seq']]['same'].append(r['tid'])
        else: r['same'] = []; seen[r['seq']] = r; keep.append(r)
    keep.sort(key=lambda r: (r['iso'] == '', r['iso'], r['tid']))
    out.append(dict(info, iso=keep))
out.sort(key=lambda g: g['sym'].lower())
pickle.dump(out, open(f'{sp}_genes.pkl', 'wb'))
pickle.dump(dict(bg), open(f'{sp}_bg.pkl', 'wb'))
n = sum(len(g['iso']) for g in out); mb = sum(len(i['seq']) for g in out for i in g['iso']) / 1e6
print(sp, 'genes', len(out), '| distinct coding isoforms', n, f'| {mb:.0f} Mb', '| background transcripts',
      sum(len(v) for v in bg.values()), dict(stat), f'{time.time() - t0:.0f}s')
