import datetime
import string
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import UserMixin
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from uuid import uuid4

SUBSCRIBER_ROLLOUT_START = datetime.datetime(2019, 7, 21, 7, 0, 0, 0)
NONSUBSCRIBER_ROLLOUT_START = datetime.datetime(2019, 7, 28, 7, 0, 0, 0)

USERNAME_SET = frozenset(string.ascii_letters + string.digits + '-._')
BAD_USERNAMES = frozenset({"anne_droid", "annedroid", "admin", "system", "administrator", "moderator", "rebble"})

db = SQLAlchemy()
migrate = Migrate()


group_users = db.Table('group_users', db.Model.metadata,
                   db.Column('user_id', db.Integer, db.ForeignKey('users.id', ondelete='cascade')),
                   db.Column('group_id', db.String, db.ForeignKey('groups.id', ondelete='cascade')))


class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String, nullable=False)
    name = db.Column(db.String)
    pebble_auth_uid = db.Column(db.String(24), nullable=True)
    pebble_dev_portal_uid = db.Column(db.String(24), nullable=True)
    pebble_token = db.Column(db.String, nullable=True, index=True)
    has_logged_in = db.Column(db.Boolean, nullable=False, server_default='false')
    account_type = db.Column(db.Integer, nullable=False, server_default='0')
    stripe_customer_id = db.Column(db.String, nullable=True, index=True)
    stripe_subscription_id = db.Column(db.String, nullable=True, index=True)
    subscription_expiry = db.Column(db.DateTime, nullable=True)
    groups = db.relationship('Group',
                             back_populates='users',
                             secondary=group_users,
                             passive_deletes=True,
                             lazy='dynamic')
    boot_overrides = db.Column(JSONB)
    audio_debug_mode = db.Column(db.DateTime, nullable=True)
    username = db.Column(db.String(24), unique=True, index=True)

    @property
    def has_active_sub(self):
        return self.subscription_expiry is not None and datetime.datetime.utcnow() <= self.subscription_expiry
    
    @property
    def has_timeline(self):
        return self.groups.filter_by(id='wizard').first() is not None or self.has_active_sub or \
               (datetime.datetime.utcnow() > (NONSUBSCRIBER_ROLLOUT_START + datetime.timedelta(seconds = self.id * 2)))
    
    @property
    def timeline_ttl(self):
        return 15 if self.has_active_sub else (3 * 60)

    @property
    def audio_debug_mode_enabled(self):
        return self.audio_debug_mode is not None and datetime.datetime.now() <= self.audio_debug_mode + datetime.timedelta(days=1)

    @classmethod
    def is_valid_username(cls, username):
        return set(username) <= USERNAME_SET and 4 <= len(username) <= 24 and username.lower() not in BAD_USERNAMES


class Group(db.Model):
    __tablename__ = "groups"
    id = db.Column(db.String, primary_key=True)
    users = db.relationship('User',
                            back_populates='groups',
                            secondary=group_users,
                            passive_deletes=True,
                            lazy='dynamic')


class UserIdentity(db.Model):
    __tablename__ = "user_identities"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    user = db.relationship('User')
    idp = db.Column(db.String)
    idp_user_id = db.Column(db.String, nullable=False)
db.Index('user_identity_idp_id_index', UserIdentity.idp, UserIdentity.idp_user_id)


class AuthClient(db.Model):
    __tablename__ = "oauth_clients"
    name = db.Column(db.String)
    client_id = db.Column(db.String(40), primary_key=True)
    client_secret = db.Column(db.String(55), unique=True, index=True, nullable=False)
    redirect_uris = db.Column(ARRAY(db.String))
    is_confidential = db.Column(db.Boolean)
    default_scopes = db.Column(ARRAY(db.String))
    is_rws = db.Column(db.Boolean, server_default='false') # Internal clients do not need confirmation for OAuth.

    @property
    def client_type(self):
        return 'confidential' if self.is_confidential else 'public'

    @property
    def default_redirect_uri(self):
        return self.redirect_uris[0]

    def get_client_id(self):
        return self.client_id

    def get_default_redirect_uri(self):
        return self.default_redirect_uri

    def get_allowed_scope(self, scope):
        return scope or ' '.join(self.default_scopes or [])

    def check_redirect_uri(self, redirect_uri):
        return redirect_uri in (self.redirect_uris or [])

    def check_client_secret(self, client_secret):
        return not self.is_confidential or client_secret == self.client_secret # todo: harden

    def check_endpoint_auth_method(self, method, endpoint):
        return not self.is_confidential or method != 'none'

    def check_response_type(self, response_type):
        return response_type == 'code'

    def check_grant_type(self, grant_type):
        return grant_type in ('authorization_code', 'refresh_token')


class IssuedToken(db.Model):
    __tablename__ = "issued_tokens"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    user = db.relationship('User')
    client_id = db.Column(db.String(40), db.ForeignKey('oauth_clients.client_id'), nullable=False)
    client = db.relationship('AuthClient')
    scopes = db.Column(ARRAY(db.String))
    expires = db.Column(db.DateTime)
    access_token = db.Column(db.String, unique=True)
    refresh_token = db.Column(db.String, unique=True)
    token_type = 'bearer'

    def check_client(self, client):
        return self.client_id == client.client_id

    def get_scope(self):
        return ' '.join(self.scopes or [])

    def delete(self):
        db.session.delete(self)
        db.session.commit()
        return self


class WizardAuditLog(db.Model):
    __tablename__ = "wizard_audit_log"
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    user = db.relationship('User')
    what = db.Column(db.String)


class Election(db.Model):
    __tablename__ = "elections"
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String, nullable=False)
    name = db.Column(db.String, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    ends_at = db.Column(db.DateTime, nullable=False)
    minimum_user_id = db.Column(db.Integer) # this actually is maximum, but the name is already in the database, so it is what it is.  maybe 'minimum_user_id' that is not eligible to vote!
    public = db.Column(db.Boolean, server_default='false', nullable=False)


class Candidate(db.Model):
    __tablename__ = "candidates"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)
    description = db.Column(db.Text, nullable=False)
    election_id = db.Column(db.Integer, db.ForeignKey('elections.id'), nullable=False)
    election = db.relationship('Election')


class VoteReceipt(db.Model):
    """
    Receipt that any given user has voted in any given election.
    """
    __tablename__ = "votereceipts"
    id = db.Column(db.Integer, primary_key=True)
    election_id = db.Column(db.Integer, db.ForeignKey('elections.id'), nullable=False)
    election = db.relationship('Election')
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    user = db.relationship('User')
    voted_at = db.Column(db.DateTime)
db.Index('votereceipts_user_id_election_id_index', VoteReceipt.user_id, VoteReceipt.election_id, unique=True)


class Vote(db.Model):
    __tablename__ = "votes"
    uuid = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid4) # decouple this from votereceipt!
    election_id = db.Column(db.Integer, db.ForeignKey('elections.id'), nullable=False)
    election = db.relationship('Election')
    vote = db.Column(ARRAY(db.Integer))


def init_app(app):
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    migrate.init_app(app, db)
