package Mem20CE;
use strict;
use warnings;

# Perl client for mem20-ce (Apache-2.0).
#
# Talks to the Core Edition through the `mem20-ce` CLI, which must be on
# PATH (`pip install mem20-ce`). Every method below runs a real CLI call
# and returns its parsed result — nothing here is a stub.
#
#   my $c = Mem20CE->new;
#   my $id = $c->remember("the deploy key rotates Monday", tags => ["ops"]);
#   my $res = $c->recall("deploy key");
#   my $rep = $c->contamination;

use IPC::Open3;
use JSON::PP qw(decode_json);
use Symbol qw(gensym);

our $VERSION = '0.2.0';

sub new {
    my ($class, %args) = @_;
    my $self = {
        store_path => $args{store_path} // "$ENV{HOME}/.mem20-ce/store",
        cli        => $args{cli} // 'mem20-ce',
    };
    return bless $self, $class;
}

# Store a grounded fact. Returns the record id.
# status must be one of the core epistemic vocabulary; default "observed".
sub remember {
    my ($self, $content, %opts) = @_;
    my @args = ('remember', $content, '--status', $opts{status} // 'observed');
    for my $tag (@{ $opts{tags} // [] }) {
        push @args, '--tag', $tag;
    }
    my $out = $self->_run(@args);
    $out =~ s/\s+\z//;
    return $out;
}

# Store a simulated hypothesis. Never reaches grounded indexes.
sub remember_simulated {
    my ($self, $content, %opts) = @_;
    my $out = $self->_run('simulate', $content, '--status',
                           $opts{status} // 'hypothesis');
    $out =~ s/\s+\z//;
    return $out;
}

# Promote a simulated record to grounded. Requires recognised evidence:
# a confirmation string, or a prediction ref + observed outcome pair.
# Returns the new grounded record id.
sub promote {
    my ($self, $record_id, %opts) = @_;
    my @args = ('promote', $record_id);
    push @args, '--confirmation', $opts{confirmation} if $opts{confirmation};
    push @args, '--prediction-ref', $opts{prediction_ref} if $opts{prediction_ref};
    push @args, '--observed-outcome', $opts{observed_outcome} if $opts{observed_outcome};
    my $out = $self->_run(@args);
    $out =~ s/\s+\z//;
    return $out;
}

# Recall from the grounded partition only. Returns the parsed JSON hashref:
# { hits => [...], healthy => ..., diagnostic => {...} }.
sub recall {
    my ($self, $query, %opts) = @_;
    return decode_json($self->_run('recall', $query, '-k', $opts{k} // 5));
}

# Contamination audit. Returns the parsed JSON report hashref.
sub contamination {
    my ($self) = @_;
    return decode_json($self->_run('contamination'));
}

# Combined health + contamination + drift. Returns the parsed JSON hashref.
sub health {
    my ($self) = @_;
    return decode_json($self->_run('health'));
}

sub _run {
    my ($self, @args) = @_;
    my @cmd = ($self->{cli}, '--store', $self->{store_path}, @args);
    my ($in, $out, $err);
    $err = gensym;
    my $pid = eval { open3($in, $out, $err, @cmd) };
    if (!$pid) {
        die "mem20-ce CLI not found on PATH; install it with `pip install mem20-ce`\n";
    }
    close $in;
    my $stdout = do { local $/; <$out> };
    my $stderr = do { local $/; <$err> };
    $stdout = '' unless defined $stdout;
    $stderr = '' unless defined $stderr;
    waitpid($pid, 0);
    my $code = $? >> 8;
    if ($code != 0) {
        $stderr =~ s/\s+\z//;
        die "mem20-ce $args[0] failed: $stderr\n";
    }
    return $stdout;
}

1;
